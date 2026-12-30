"""
API for retrieving and setting dates.
"""

import logging
from collections import defaultdict
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

from django.conf import settings
from django.core.exceptions import ValidationError
from django.db import transaction
from django.db.models import DateTimeField, Exists, ExpressionWrapper, F, ObjectDoesNotExist, OuterRef, Prefetch, Q
from edx_django_utils.cache.utils import TieredCache
from opaque_keys import InvalidKeyError
from opaque_keys.edx.keys import CourseKey, UsageKey

from . import models
from .utils import get_schedule_for_user

try:
    from openedx.core.djangoapps.schedules.models import Schedule
# TODO: Move schedules into edx-when
except ImportError:
    Schedule = None

log = logging.getLogger(__name__)

FIELDS_TO_EXTRACT = ('due', 'start', 'end')
DB_BULK_BATCH_SIZE = 500


def _content_dates_cache_key(course_key, query_dict, subsection_and_higher_only, published_version):
    """
    Memcached key for ContentDates given course_key, filter args, subsection and higher blocks, and published version.

    Adding the course's published version makes cache invalidation unnecessary,
    as setting new course block dates will always be a new course version.
    """
    query_dict_str = ".".join(
        sorted(
            "{},{}".format(key, value or "")
            for key, value in query_dict.items()
        )
    )
    subsection_and_higher_only_str = ''
    if subsection_and_higher_only:
        subsection_and_higher_only_str = 'subsection_and_higher_only'
    published_version_str = ''
    if published_version:
        published_version_str = published_version

    return f'edx-when.content_dates:{course_key}:{query_dict_str}:'\
           f'{subsection_and_higher_only_str}:{published_version_str}'


def _ensure_key(key_class, key_obj):
    if not isinstance(key_obj, key_class):
        key_obj = key_class.from_string(key_obj)
    return key_obj


def _are_relative_dates_enabled(course_key=None):
    """
    Return whether it's OK to consider relative dates. If not, pretend those database entries don't exist.
    """
    try:
        # It's bad form to depend on LMS code from inside a plugin like this. But we gracefully fail, and this is
        # temporary code anyway, while we develop this feature.
        from openedx.features.course_experience import RELATIVE_DATES_FLAG  # pylint: disable=import-outside-toplevel
    except ImportError:
        return False

    return RELATIVE_DATES_FLAG.is_enabled(course_key)


def is_enabled_for_course(course_key):
    """
    Return whether edx-when is enabled for this course.
    """
    return models.ContentDate.objects.filter(course_id=course_key, active=True).exists()


def set_dates_for_course(course_key, items):
    """
    Set dates for blocks.

    items: iterator of (location, field metadata dictionary)
    """
    with transaction.atomic():
        active_date_ids = []

        for location, fields in items:
            for field in FIELDS_TO_EXTRACT:
                if field in fields:
                    val = fields[field]
                    if val:
                        log.info('Setting date for %r, %s, %r', location, field, val)
                        active_date_ids.append(
                            set_date_for_block(course_key, location, field, val)
                        )

        # Now clear out old dates that we didn't touch
        _clear_dates_for_course(course_key, active_date_ids)


def _clear_dates_for_course(course_key, keep=None):
    """
    Set all dates to inactive.

    This method changes currently-cached rows - but the cache key contains the course's published version.
    And the calling method is *only* invoked upon course publish, which guarantees that a new course published
    version will be used to get course dates after this call is made, invalidating existing cache entries.

    Arguments:
        course_key: either a CourseKey or string representation of same
        keep: an iterable of ContentDate ids to keep active
    """
    course_key = _ensure_key(CourseKey, course_key)
    dates = models.ContentDate.objects.filter(course_id=course_key, active=True)
    if keep:
        dates = dates.exclude(id__in=keep)
    dates.update(active=False)


def _get_end_dates_from_content_dates(qset):
    """
    Get end and cutoff dates from a queryset of ContentDates.
    """
    end_content_date = list(filter(lambda cd: cd.location.block_type == 'course' and cd.field == 'end', qset))
    if not end_content_date:
        return None, None

    end_datetime = end_content_date[0].policy.abs_date

    # Note the date where a learner has just enough time to hit every due date before the course ends on them.
    # (this is to prevent a learner starting a course a week from end date and having 8 weeks of homework due in 1)
    last_date = max((cd.policy.rel_date for cd in qset if cd.field == 'due' and cd.policy.rel_date), default=None)
    cutoff_datetime = end_datetime - last_date if last_date else end_datetime

    return end_datetime, cutoff_datetime


def _resolve_policy_dates(
        content_dates, schedule=None, end_datetime=None, cutoff_datetime=None, course_id=None
):
    """
    Resolve ContentDate objects to their policy-derived datetimes.

    Passes schedule/end/cutoff so relative dates (self-paced courses) are included.
    Silently skips entries that require a schedule when none is available.

    Arguments:
        content_dates: iterable of ContentDate objects to resolve.
        schedule: Schedule obj (optional), used for relative date calculations.
        end_datetime: course end datetime (optional), caps relative dates.
        cutoff_datetime: cutoff datetime (optional) for self-paced late starters.
        course_id: CourseKey (optional). When provided, each location is normalized
            with ``location.map_into_course(course_id)``.

    Returns:
        Tuple ``(dates, policies)`` where ``dates`` maps ``(location, field)`` tuples to
        resolved datetimes and ``policies`` maps ``content_date.id`` to the same key
        (used to apply user overrides).
    """
    dates = {}
    policies = {}
    for cdate in content_dates:
        location = cdate.location.map_into_course(course_id) if course_id else cdate.location
        key = (location, cdate.field)
        try:
            dates[key] = cdate.policy.actual_date(schedule, end_datetime, cutoff_datetime)
        except models.MissingScheduleError:
            pass
        policies[cdate.id] = key
    return dates, policies


def _has_date(user_date):
    """
    Return whether the UserDate overrides the date. Without a date of its own, the policy date applies.
    """
    return user_date.abs_date is not None or user_date.rel_date is not None


def _only_overridden(user_dates):
    """
    Limit a UserDate queryset to the dates that have been overridden for the user at least once.

    All rows of such a date are kept, because a later row without a date removes the override.
    """
    overrides = models.UserDate.objects.filter(
        user_id=OuterRef('user_id'), content_date_id=OuterRef('content_date_id')
    ).exclude(abs_date__isnull=True, rel_date__isnull=True)
    return user_dates.filter(Exists(overrides))


def _processed_results_cache_key(
        course_id, user_id, schedule, allow_relative_dates,
        subsection_and_higher_only, published_version
):  # pylint: disable=too-many-positional-arguments
    """
    Construct the cache key, incorporating all parameters which would cause a different query set to be returned.
    """
    cache_key = 'course_dates.%s' % course_id
    if user_id:
        cache_key += '.%s' % user_id
    if schedule:
        cache_key += '.schedule-%s' % schedule.start_date
    if allow_relative_dates:
        cache_key += '.with-rel-dates'
    if subsection_and_higher_only:
        # cache key incremented with ".v2" so we don't mix buggy cached data with fixed data
        cache_key += '.subsection_and_higher_only.v2'
    cache_key += '.%s' % published_version if published_version else ''
    return cache_key


# TODO: Record dates for every block in the course, not just the ones where the block
# has an explicitly set date.
def get_dates_for_course(
        course_id,
        user=None, use_cached=True, schedule=None,
        subsection_and_higher_only=False, published_version=None
):  # pylint: disable=too-many-positional-arguments
    """
    Return dictionary of dates for the given course_id and optional user.

        key: block location, field name
        value: datetime object

    Arguments:
        course_id: either a CourseKey or string representation of same
        user: None, an int (user_id), or a User object
        use_cached: bool (optional) - skips cache lookups (but not saves) if False
        schedule: Schedule obj (optional) - override for a user's enrollment Schedule, used
            for relative date calculations
        subsection_and_higher_only: bool (optional) - only returns dates for blocks at the subsection
            level and higher (i.e. course, section (chapter), subsection (sequential)).
        published_version: (optional) string representing the ID of the course's published version
    """
    course_id = _ensure_key(CourseKey, course_id)
    log.debug("Getting dates for %s as %s", course_id, user)
    allow_relative_dates = _are_relative_dates_enabled(course_id)

    user_id = None
    if user:
        if isinstance(user, int):
            user_id = user
        else:
            user_id = user.id if not user.is_anonymous else ''

    if schedule is None and user is not None and user_id != '':
        schedule = get_schedule_for_user(user_id, course_id, use_cached=use_cached)

    # Construct the cache key, incorporating all parameters which would cause a different
    # query set to be returned.
    processed_results_cache_key = _processed_results_cache_key(
        course_id, user_id, schedule, allow_relative_dates, subsection_and_higher_only, published_version
    )

    dates = None
    cached_response = TieredCache.get_cached_response(processed_results_cache_key)
    if cached_response.is_found:
        dates = cached_response.value

    if use_cached and dates is not None:
        return dates

    rel_lookup = {} if allow_relative_dates else {'policy__rel_date': None}

    # If more possible permutations are added to rel_lookup, be sure to also add
    # to cache invalidation in clear_dates_for_course. This is only safe to do
    # because a) we serialize to cache with pickle; b) we don't write to
    # ContentDate in this function; This is not a great long-term solution.
    raw_results_cache_key = _content_dates_cache_key(
        course_id, rel_lookup, subsection_and_higher_only, published_version
    )
    qset = None
    if use_cached:
        cached_response = TieredCache.get_cached_response(raw_results_cache_key)
        if cached_response.is_found:
            qset = cached_response.value
    if qset is None:
        qset = models.ContentDate.objects.filter(course_id=course_id, active=True, **rel_lookup)
        if subsection_and_higher_only:
            # Include NULL block_type values as well because of lazy rollout.
            qset = qset.filter(
                Q(block_type__in=('course', 'chapter', 'sequential')) |
                Q(block_type__isnull=True)
            )

        qset = list(
            qset.select_related('policy')
                .only(
                    "course_id", "policy__rel_date",
                    "policy__abs_date", "location", "field"
                )
        )
        TieredCache.set_all_tiers(raw_results_cache_key, qset)

    end_datetime, cutoff_datetime = _get_end_dates_from_content_dates(qset)

    dates, policies = _resolve_policy_dates(
        qset, schedule, end_datetime, cutoff_datetime, course_id=course_id
    )

    if user_id:
        user_dates = models.UserDate.objects.filter(
            user_id=user_id,
            content_date__course_id=course_id,
            content_date__active=True,
        ).select_related(
            'content_date', 'content_date__policy'
        ).order_by('modified')
        latest_user_dates = {userdate.content_date_id: userdate for userdate in user_dates}
        for userdate in latest_user_dates.values():
            if not _has_date(userdate):
                # Keep the policy date resolved above: it respects the course end and the cutoff.
                continue
            try:
                dates[policies[userdate.content_date_id]] = userdate.actual_date
            except (ValueError, ObjectDoesNotExist, KeyError):
                log.warning("Unable to read date for %s", userdate.content_date, exc_info=True)

    TieredCache.set_all_tiers(processed_results_cache_key, dates)

    return dates


def get_date_for_block(course_id, block_id, name='due', user=None, published_version=None):
    """
    Return the date for block in the course for the (optional) user.

    Arguments:
        course_id: either a CourseKey or string representation of same
        block_id: either a UsageKey or string representation of same
        name (optional): the name of the date field to read
        user: None, an int, or a User object
        published_version: (optional) string representing the ID of the course's published version
    """
    try:
        return get_dates_for_course(
            course_id, user=user, published_version=published_version
        ).get(
            (_ensure_key(UsageKey, block_id), name),
            None
        )
    except InvalidKeyError:
        return None


def get_overrides_for_block(course_id, block_id):
    """
    Return list of date overrides for a block. Removed overrides are not listed.

    Arguments:
        course_id: either a CourseKey or string representation of same
        block_id: either a UsageKey or string representation of same

    Returns:
        list of (username, full_name, date, email, location)
    """
    course_id = _ensure_key(CourseKey, course_id)
    block_id = _ensure_key(UsageKey, block_id)

    query = _only_overridden(models.UserDate.objects.filter(
        content_date__course_id=course_id,
        content_date__location=block_id,
        content_date__active=True,
    )).order_by('-modified')
    dates = []
    users = set()
    for udate in query:
        if udate.user_id in users:
            continue

        users.add(udate.user_id)
        if not _has_date(udate):
            continue
        username = udate.user.username
        try:
            full_name = udate.user.profile.name
        except AttributeError:
            full_name = 'unknown'
        override = udate.actual_date
        email = udate.user.email
        location = udate.content_date.location
        dates.append((username, full_name, override, email, location))
    return dates


def get_overrides_for_user(course_id, user):
    """
    Return all user date overrides for a particular course. Removed overrides are not listed.

    Arguments:
        course_id: either a CourseKey or string representation of same
        user: a User object

    Returns:
        iterator of {'location': location, 'actual_date': date}
    """
    course_id = _ensure_key(CourseKey, course_id)

    query = _only_overridden(models.UserDate.objects.filter(
        content_date__course_id=course_id,
        user=user,
        content_date__active=True,
    )).order_by('-modified')
    blocks = set()
    for udate in query:
        if udate.content_date.location in blocks:
            continue

        blocks.add(udate.content_date.location)
        if not _has_date(udate):
            continue
        yield {'location': udate.content_date.location, 'actual_date': udate.actual_date}


def get_overrides_for_course(course_id):
    """
    Return all date overrides for a particular course. Removed overrides are not listed.

    Arguments:
        course_id: either a CourseKey or string representation of same

    Returns:
        list of (username, full_name, email, location, date)
    """
    course_id = _ensure_key(CourseKey, course_id)

    query = _only_overridden(models.UserDate.objects.filter(
        content_date__course_id=course_id,
        content_date__active=True,
    )).order_by('-modified')

    dates = []
    seen = set()
    for udate in query:
        key = (udate.user_id, udate.content_date_id)
        if key in seen:
            # We've already seen an override for this user and block combination, so skip it.
            # We order by modified date descending, so we know we've already seen the latest
            # override for this user and block.
            continue
        seen.add(key)
        if not _has_date(udate):
            continue

        username = udate.user.username
        try:
            full_name = udate.user.profile.name
        except AttributeError:
            full_name = 'unknown'
        email = udate.user.email
        override = udate.actual_date
        location = udate.content_date.location
        dates.append((username, full_name, email, location, override))
    return dates


def _set_content_date_policy(date_kwargs, content_date):
    """
    Assign a DatePolicy matching ``date_kwargs`` to ``content_date``.

    Reuses an existing DatePolicy with the same values when present, otherwise creates one.
    """
    existing_policies = list(models.DatePolicy.objects.filter(**date_kwargs).order_by('id'))
    if existing_policies:
        content_date.policy = existing_policies[0]
    else:
        content_date.policy = models.DatePolicy.objects.create(**date_kwargs)


def set_date_for_block(
        course_id, block_id, field, date_or_timedelta,
        user=None, reason='', actor=None
):  # pylint: disable=too-many-positional-arguments
    """
    Save the date for a particular field in a block.

    date_or_timedelta: The absolute or relative date to set for the block
    user: user object to override date
    reason: explanation for override
    actor: user object of person making the override

    Returns:
        a unique id for this block date
    """
    course_id = _ensure_key(CourseKey, course_id)
    block_id = _ensure_key(UsageKey, block_id)

    if date_or_timedelta is None:
        date_kwargs = {'rel_date': None, 'abs_date': None}
    elif isinstance(date_or_timedelta, timedelta):
        date_kwargs = {'rel_date': date_or_timedelta}
    else:
        date_kwargs = {'abs_date': date_or_timedelta}

    with transaction.atomic(savepoint=False):  # this is frequently called in a loop, let's avoid the savepoints
        try:
            existing_date = models.ContentDate.objects.select_related('policy').get(
                course_id=course_id, location=block_id, field=field
            )
            needs_save = not existing_date.active
            existing_date.active = True
        except models.ContentDate.DoesNotExist as error:
            if user:
                # A UserDate creation below requires an existing ContentDate.
                raise MissingDateError(block_id) from error
            existing_date = models.ContentDate(course_id=course_id, location=block_id, field=field)
            _set_content_date_policy(date_kwargs, existing_date)
            needs_save = True

        # Determine if ourse block date is for a particular user -or- for the course in general.
        if user and not user.is_anonymous:
            userd = models.UserDate(
                user=user,
                actor=actor,
                reason=reason or '',
                content_date=existing_date,
                **date_kwargs
            )
            try:
                userd.full_clean()
            except ValidationError as error:
                raise InvalidDateError(userd.actual_date) from error
            userd.save()
            log.info('Saved override for user=%d loc=%s date=%s', userd.user_id, userd.location, userd.actual_date)
        else:
            if date_or_timedelta not in (existing_date.policy.abs_date, existing_date.policy.rel_date):
                log.info(
                    'updating policy %r %r -> %r',
                    existing_date,
                    existing_date.policy.abs_date or existing_date.policy.rel_date,
                    date_or_timedelta
                )
                _set_content_date_policy(date_kwargs, existing_date)
                needs_save = True

        # Sync the block_type for the ContentDate, if needed.
        if existing_date.block_type != block_id.block_type:
            existing_date.block_type = block_id.block_type
            needs_save = True

        if needs_save:
            existing_date.save()
        return existing_date.id


def get_schedules_with_due_date(course_id, assignment_date):
    """
    Get all Schedules with assignments due on a specific date for a Course.

    Arguments:
        course_id: either a CourseKey or string representation of same
        assignment_date: a date object

    Returns:
        a QuerySet of Schedule objects for Users who have content due on the specified assignment_date
    """
    # A UserDate without a date is not an override: the learner is covered by the course dates below.
    user_ids = models.UserDate.objects.select_related('content_date', 'content_date__policy').exclude(
        abs_date__isnull=True, rel_date__isnull=True
    ).annotate(
        computed_date=ExpressionWrapper(
            F('content_date__policy__abs_date') + F('rel_date'),
            output_field=DateTimeField()
        ),
    ).filter(
        Q(computed_date__date=assignment_date, abs_date__isnull=True) |
        Q(content_date__policy__abs_date__date=assignment_date, rel_date__isnull=True)
    ).values_list('user_id', flat=True).distinct()

    schedules = Schedule.objects.filter(
        enrollment__course_id=course_id,
        enrollment__user_id__in=user_ids,
    )

    # Get all relative dates for a course, we want them distinct, it doesn't matter how many of each due date there is
    rel_dates = models.ContentDate.objects.filter(
        course_id=course_id,
        active=True,
        policy__rel_date__isnull=False,
    ).select_related('policy').values_list('policy__rel_date', flat=True).distinct()

    # Using those relative dates, get all Schedules that have a "hit" by working backwards to the start_date
    rel_start_dates = [assignment_date - rel_date for rel_date in rel_dates]

    if rel_start_dates:
        # Exclude any user that has an overridden date for a course on the specified day so there aren't duplicates
        schedules = Schedule.objects.filter(
            enrollment__course_id=course_id,
            enrollment__is_active=True,
            start_date__date__in=rel_start_dates,
        ).exclude(enrollment__user_id__in=user_ids).select_related('enrollment') | schedules

    # Add in all users with relative dates to exclude from the absolute dates query to prevent duplicates
    user_ids = schedules.all().values_list('enrollment__user_id', flat=True).distinct()

    has_abs_date_on_day = models.ContentDate.objects.filter(
        course_id=course_id,
        active=True,
        policy__abs_date__date=assignment_date,
    ).first()

    # If there is an absolute day for this specified date for this
    # course, we want all active schedules to receive an email
    if has_abs_date_on_day:
        schedules = Schedule.objects.filter(
            enrollment__course_id=course_id,
            enrollment__is_active=True,
        ).exclude(enrollment__user_id__in=user_ids).select_related('enrollment') | schedules

    return schedules


@dataclass
class Assignment:
    """
    Represents an assignment with a title, due date, block key, and optional subsection name.
    """

    title: str
    date: datetime | None
    block_key: UsageKey
    subsection_name: str = ''

    def __post_init__(self):
        """
        Validate the assignment object.
        """
        if self.date is not None and not isinstance(self.date, datetime):
            raise TypeError("date must be a datetime object or None")
        if not isinstance(self.block_key, UsageKey):
            raise TypeError("block_key must be a UsageKey object")


def update_or_create_assignments_due_dates(course_key, assignments: list[Assignment]):
    """
    Update or create due dates for a list of assignments in a course.

    Each assignment's due date is written to ContentDate. If a ContentDate already
    exists for (course_key, assignment.block_key, 'due'), it is updated; otherwise
    a new one is created. All operations are performed inside a single database
    transaction.

    Row identity is (course_id, location, field='due'); ``block_type`` stores the
    structural XBlock type (e.g. 'sequential') and is not part of the lookup. The
    DatePolicy is resolved via `_set_content_date_policy` so concurrent calls
    do not create duplicate DatePolicy rows.

    Arguments:
        course_key: CourseKey or string representation of the course.
        assignments: List of Assignment instances. Assignments with missing date or
            title are skipped (with a warning). Use Assignment.subsection_name for
            the containing subsection when available; it is stored separately from
            assignment_title.

    Returns:
        None
    """
    course_key = _ensure_key(CourseKey, course_key)
    with transaction.atomic():
        for assignment in assignments:
            log.info(
                "Updating assignment '%s' with due date '%s' for course %s",
                assignment.title,
                assignment.date,
                course_key
            )
            if not all((assignment.date, assignment.title)):
                log.warning(
                    "Skipping assignment '%s' for course %s because it has no date or title",
                    assignment,
                    course_key
                )
                continue
            try:
                content_date = models.ContentDate.objects.select_related('policy').get(
                    course_id=course_key,
                    location=assignment.block_key,
                    field='due',
                )
            except models.ContentDate.DoesNotExist:
                content_date = models.ContentDate(
                    course_id=course_key,
                    location=assignment.block_key,
                    field='due',
                )
            _set_content_date_policy({'abs_date': assignment.date}, content_date)
            content_date.block_type = assignment.block_key.block_type
            content_date.assignment_title = assignment.title
            content_date.course_name = course_key.course
            content_date.subsection_name = assignment.subsection_name
            content_date.active = True
            content_date.save()


def get_user_dates(course_id, user_id, block_types=None, block_keys=None, date_types=None):
    """
    Get all user dates for a course with optional filters.

    Arguments:
        course_id: either a CourseKey or string representation of same
        user_id: User ID
        block_types: optional list of block types to filter by (e.g., ['sequential', 'vertical'])
        block_keys: optional list of UsageKey objects or strings to filter by
        date_types: optional list of date field types to filter by (e.g., ['due', 'start', 'end'])

    Returns:
        dict with keys as (location, field) tuples and values as date objects
        User overrides take priority over content defaults
    """
    course_id = _ensure_key(CourseKey, course_id)
    allow_relative_dates = _are_relative_dates_enabled(course_id)

    content_dates_query = models.ContentDate.objects.filter(
        course_id=course_id,
        active=True,
    ).select_related('policy')

    if not allow_relative_dates:
        content_dates_query = content_dates_query.filter(policy__rel_date__isnull=True)

    if block_types:
        content_dates_query = content_dates_query.filter(block_type__in=block_types)

    if block_keys:
        normalized_keys = [_ensure_key(UsageKey, key) for key in block_keys]
        content_dates_query = content_dates_query.filter(location__in=normalized_keys)

    if date_types:
        content_dates_query = content_dates_query.filter(field__in=date_types)

    content_dates = list(
        content_dates_query.prefetch_related(
            Prefetch(
                'userdate_set',
                queryset=models.UserDate.objects.filter(user_id=user_id).order_by('-modified'),
                to_attr='user_overrides'
            )
        )
    )

    schedule = get_schedule_for_user(user_id, course_id)

    course_dates_for_bounds = list(
        models.ContentDate.objects.filter(course_id=course_id, active=True).select_related('policy')
    )
    end_datetime, cutoff_datetime = _get_end_dates_from_content_dates(course_dates_for_bounds)
    dates, _ = _resolve_policy_dates(content_dates, schedule, end_datetime, cutoff_datetime)

    for content_date in content_dates:
        # Without a date in the latest row, keep the policy date: it respects the course end and the cutoff.
        if content_date.user_overrides and _has_date(content_date.user_overrides[0]):
            try:
                actual_date = content_date.user_overrides[0].actual_date
            except models.MissingScheduleError:
                continue
            dates[(content_date.location, content_date.field)] = actual_date

    return dates


def get_locations_with_due_dates(course_key):
    """
    Return the set of block locations that already have an active 'due' ContentDate for the given course.

    Arguments:
        course_key: either a CourseKey or string representation of same

    Returns:
        set of UsageKey objects representing blocks with existing due dates
    """
    course_key = _ensure_key(CourseKey, course_key)
    return set(
        models.ContentDate.objects.filter(course_id=course_key, field='due', active=True)
        .values_list('location', flat=True)
    )


@dataclass
class UserAssignment:
    """
    Represents an assignment as seen by one learner: where it starts for them and whether it is gated.
    """

    block_key: UsageKey
    first_component_block_id: UsageKey | str | None = None
    is_content_gated: bool = False

    def __post_init__(self):
        """
        Validate the assignment and normalize the first component key.
        """
        if not isinstance(self.block_key, UsageKey):
            raise TypeError("block_key must be a UsageKey object")
        self.first_component_block_id = (
            _ensure_key(UsageKey, self.first_component_block_id) if self.first_component_block_id else None
        )


def sync_user_dates(course_key, user_id, assignments: list[UserAssignment]):
    """
    Make a learner's UserDate rows in a course match the assignments they can see.

    The learner gets a UserDate for each active ``start`` and ``end`` ContentDate of the course
    block and for the active ``due`` ContentDate of each given assignment:

    - if they have no row for that date, a metadata-only row (no date, no actor) is created;
    - if they have rows, including overrides, only ``first_component_block_id`` and
      ``is_content_gated`` are updated on them;
    - metadata-only rows of any other date in the course are deleted. Rows of a date that was
      ever overridden for the learner are kept.

    Dates are never written, changed or removed here: a metadata-only row resolves to the
    ContentDate policy, and overrides made with ``set_date_for_block`` keep their priority.

    The number of queries does not depend on the number of assignments. All writes are performed
    inside a single database transaction. Parallel syncs for the same learner may create duplicate
    metadata-only rows; they do not affect the learner's dates and the next sync deletes them.

    Arguments:
        course_key: either a CourseKey or string representation of same
        user_id: ID of the learner
        assignments: complete list of UserAssignment instances for the assignments the learner
            can see in the course; an assignment missing from it is treated as no longer visible.
            Assignments without an active ``due`` ContentDate are skipped.

    Returns:
        tuple ``(created, updated, deleted)`` with the number of affected UserDate rows
    """
    course_key = _ensure_key(CourseKey, course_key)
    metadata = _user_dates_metadata(course_key, assignments)

    # The row modified last decides the learner's date. Metadata-only rows are always the oldest ones, so they
    # can't take the place of an override that is being saved at the same time.
    oldest = datetime(1970, 1, 1, tzinfo=timezone.utc if settings.USE_TZ else None)

    to_create, to_update, to_delete = [], [], []
    with transaction.atomic():
        existing = _user_dates_by_content_date(course_key, user_id)

        for content_date_id, fields in metadata.items():
            user_dates = existing.pop(content_date_id, None)
            if not user_dates:
                to_create.append(models.UserDate(
                    user_id=user_id, content_date_id=content_date_id, modified=oldest, **fields
                ))
                continue
            duplicate_ids = _metadata_only_ids([user_dates])[1:]
            to_delete.extend(duplicate_ids)
            for user_date in user_dates[:len(user_dates) - len(duplicate_ids)]:
                if any(getattr(user_date, name) != value for name, value in fields.items()):
                    for name, value in fields.items():
                        setattr(user_date, name, value)
                    to_update.append(user_date)
        to_delete.extend(_metadata_only_ids(existing.values()))

        models.UserDate.objects.bulk_create(to_create, batch_size=DB_BULK_BATCH_SIZE)
        # bulk_update leaves ``modified`` untouched, so the latest override stays the latest.
        models.UserDate.objects.bulk_update(
            to_update, fields=('first_component_block_id', 'is_content_gated'), batch_size=DB_BULK_BATCH_SIZE
        )
        models.UserDate.objects.filter(id__in=to_delete).delete()

    log.debug(
        "Synced user dates for user_id=%s in %s: %d created, %d updated, %d deleted",
        user_id, course_key, len(to_create), len(to_update), len(to_delete),
    )
    return len(to_create), len(to_update), len(to_delete)


def delete_user_dates(course_key, user_id):
    """
    Delete a learner's metadata-only UserDate rows in a course, e.g. when they unenroll.

    Rows of dates the learner has an override for are kept, so the override still applies
    if the learner enrolls again.

    Arguments:
        course_key: either a CourseKey or string representation of same
        user_id: ID of the learner

    Returns:
        number of deleted UserDate rows
    """
    course_key = _ensure_key(CourseKey, course_key)
    to_delete = _metadata_only_ids(_user_dates_by_content_date(course_key, user_id).values())
    deleted, _ = models.UserDate.objects.filter(id__in=to_delete).delete()
    return deleted


def _user_dates_metadata(course_key, assignments):
    """
    Return ``{content_date_id: UserDate fields}`` for the dates a learner should have in the course.
    """
    metadata = {}
    due_date_ids = {}
    for content_date in models.ContentDate.objects.filter(course_id=course_key, active=True):
        if content_date.field == 'due':
            due_date_ids[content_date.location] = content_date.id
        elif content_date.field in ('start', 'end') and content_date.location.block_type == 'course':
            metadata[content_date.id] = {
                'first_component_block_id': content_date.location,
                'is_content_gated': False,
            }

    for assignment in assignments:
        if assignment.block_key in due_date_ids:
            metadata[due_date_ids[assignment.block_key]] = {
                'first_component_block_id': assignment.first_component_block_id,
                'is_content_gated': assignment.is_content_gated,
            }
    return metadata


def _user_dates_by_content_date(course_key, user_id):
    """
    Return the learner's UserDate rows in the course grouped by ContentDate ID, oldest rows first.
    """
    user_dates = defaultdict(list)
    for user_date in models.UserDate.objects.filter(
        user_id=user_id, content_date__course_id=course_key
    ).order_by('id'):
        user_dates[user_date.content_date_id].append(user_date)
    return user_dates


def _metadata_only_ids(user_date_groups):
    """
    Return IDs of the rows in groups (one group per ContentDate) that hold no override at all.

    A group with an override, or with a removed override (no date, but an actor), is kept
    whole: deleting part of it could bring an older override back.
    """
    return [
        user_date.id
        for user_dates in user_date_groups
        if not any(_has_date(user_date) or user_date.actor_id for user_date in user_dates)
        for user_date in user_dates
    ]


class BaseWhenException(Exception):
    pass


class MissingDateError(BaseWhenException):
    pass


class InvalidDateError(BaseWhenException):
    pass
