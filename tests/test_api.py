"""
Tests for edx_when.api
"""

import sys
from datetime import datetime, timedelta
from unittest.mock import Mock, call, patch

import ddt
from django.contrib import auth
from django.db import DatabaseError
from django.test import SimpleTestCase, TestCase
from django.urls import reverse
from edx_django_utils.cache.utils import RequestCache, TieredCache
from opaque_keys.edx.keys import CourseKey, UsageKey
from opaque_keys.edx.locator import CourseLocator

from edx_when import api, models
from edx_when.api import Assignment
from test_utils import make_block_id, make_items
from tests.test_models_app.models import DummyCourse, DummyEnrollment, DummySchedule

NUM_OVERRIDES = 3

User = auth.get_user_model()


@ddt.ddt
class ApiTests(TestCase):
    """
    Tests for edx_when.api
    """

    def setUp(self):
        super().setUp()

        self.course = DummyCourse(id='course-v1:testX+tt101+2019')
        self.course.save()

        self.course_version = 'TEST_VERSION'

        self.user = User(username='tester', email='tester@test.com')
        self.user.save()

        self.enrollment = DummyEnrollment(user=self.user, course=self.course)
        self.enrollment.save()

        self.schedule = DummySchedule(
            enrollment=self.enrollment, created=datetime(2019, 4, 1), start_date=datetime(2019, 4, 1)
        )
        self.schedule.save()

        dummy_schedule_patcher = patch('edx_when.utils.Schedule', DummySchedule)
        dummy_schedule_patcher.start()
        self.addCleanup(dummy_schedule_patcher.stop)

        relative_dates_patcher = patch('edx_when.api._are_relative_dates_enabled', return_value=True)
        relative_dates_patcher.start()
        self.addCleanup(relative_dates_patcher.stop)
        self.addCleanup(self._clear_caches)

    @staticmethod
    def _clear_caches():
        RequestCache.clear_all_namespaces()
        TieredCache.dangerous_clear_all_tiers()

    @patch('edx_when.api.Schedule', DummySchedule)
    def test_get_schedules_with_due_date_for_abs_date(self):
        self.schedule.start_date = datetime(2019, 3, 22)
        items = make_items(with_relative=False)
        assignment_date = items[0][1].get('due')
        api.set_date_for_block(items[0][0].course_key, items[0][0], 'due', assignment_date)
        # Specify the actual assignment due date so this will return true
        schedules = api.get_schedules_with_due_date(items[0][0].course_key, datetime.date(assignment_date))
        assert len(schedules) > 0
        for schedule in schedules:
            assert schedule.enrollment.course_id == items[0][0].course_key
            assert schedule.enrollment.user.id == self.user.id

    @patch('edx_when.api.Schedule', DummySchedule)
    def test_get_schedules_with_due_date_for_rel_date(self):
        items = make_items(with_relative=False)
        api.set_dates_for_course(items[0][0].course_key, items)
        relative_date = timedelta(days=2)
        api.set_date_for_block(items[0][0].course_key, items[0][0], 'due', relative_date)
        assignment_date = items[0][1].get('due') + relative_date
        # Move the schedule's start to the first assignment's original due since it's now offset
        self.schedule.start_date = items[0][1].get('due')
        self.schedule.save()
        # Specify the actual assignment due date so this will return true
        schedules = api.get_schedules_with_due_date(items[0][0].course_key, assignment_date.date())
        assert len(schedules) > 0
        for schedule in schedules:
            assert schedule.enrollment.course_id == items[0][0].course_key
            assert schedule.enrollment.user.id == self.user.id

    @patch('edx_when.api.Schedule', DummySchedule)
    def test_get_schedules_with_due_date_for_abs_user_dates(self):
        items = make_items(with_relative=True)
        api.set_dates_for_course(items[0][0].course_key, items)
        assignment_date = items[0][1].get('due')
        api.set_date_for_block(items[0][0].course_key, items[0][0], 'due', assignment_date, user=self.user)
        models.UserDate.objects.create(
            abs_date=assignment_date,
            user=self.user,
            content_date=models.ContentDate.objects.first(),
        )
        # Specify the actual assignment due date so this will return true
        schedules = api.get_schedules_with_due_date(items[0][0].course_key, assignment_date.date())
        assert len(schedules) == 1  # Make sure there's only one schedule, we should not have duplicates
        assert schedules[0].enrollment.course_id == items[0][0].course_key
        assert schedules[0].enrollment.user.id == self.user.id

    @patch('edx_when.api.Schedule', DummySchedule)
    def test_get_schedules_with_due_date_for_rel_user_dates(self):
        items = make_items(with_relative=True)
        api.set_dates_for_course(items[0][0].course_key, items)
        assignment_date = items[0][1].get('due')
        api.set_date_for_block(items[0][0].course_key, items[0][0], 'due', assignment_date, user=self.user)
        models.UserDate.objects.create(
            rel_date=timedelta(days=2),
            user=self.user,
            content_date=models.ContentDate.objects.first(),
        )
        # Specify the actual assignment due date so this will return true
        schedules = api.get_schedules_with_due_date(items[0][0].course_key, assignment_date.date())
        assert len(schedules) == 1  # Make sure there's only one schedule, we should not have duplicates
        assert schedules[0].enrollment.course_id == items[0][0].course_key
        assert schedules[0].enrollment.user.id == self.user.id

    @patch('edx_when.api.Schedule', DummySchedule)
    def test_get_schedules_with_due_date_ignores_user_dates_without_date(self):
        """
        A UserDate without a date in one course doesn't make the learner due in another course.
        """
        assignment_date = datetime(2019, 3, 22)
        other_block = make_block_id(CourseLocator('testX', 'tt102', '2019'))
        api.set_date_for_block(other_block.course_key, other_block, 'due', assignment_date)
        api.set_date_for_block(other_block.course_key, other_block, 'due', None, user=self.user)

        schedules = api.get_schedules_with_due_date(self.course.id, assignment_date.date())

        assert not schedules

    def test_set_dates_for_course(self):
        items = make_items()
        api.set_dates_for_course(items[0][0].course_key, items)

        cdates = models.ContentDate.objects.all()
        assert len(cdates) == NUM_OVERRIDES

    def test_get_dates_for_course_outline(self):
        items = make_items()
        course_key = items[0][0].course_key
        items.append((make_block_id(course_key, block_type='video'), {'start': datetime(2019, 3, 21), 'test': '1'}))
        api.set_dates_for_course(course_key, items)
        # Ensure the video block *was* returned normally.
        retrieved = api.get_dates_for_course(
            course_key, subsection_and_higher_only=False, published_version=self.course_version
        )
        assert len(retrieved) == NUM_OVERRIDES + 1
        # Ensure the video block *was not* returned with subsection and higher blocks.
        retrieved = api.get_dates_for_course(
            course_key, subsection_and_higher_only=True, published_version=self.course_version
        )
        assert len(retrieved) == NUM_OVERRIDES

        # Set all the ContentDates for this course's structural blocks to have
        # None for their block_type to test compatibilty with a half-migrated
        # state. They should still be returned by get_dates_for_course with
        # subsection_and_higher_only=True.
        structural_dates = models.ContentDate.objects.filter(
            course_id=course_key,
            block_type__in=['course', 'chapter', 'sequential']
        )
        structural_dates.update(block_type=None)
        retrieved = api.get_dates_for_course(
            course_key, subsection_and_higher_only=True, published_version=self.course_version, use_cached=False
        )
        assert len(retrieved) == NUM_OVERRIDES

    def test_get_dates_for_course(self):
        items = make_items()
        api.set_dates_for_course(items[0][0].course_key, items)
        retrieved = api.get_dates_for_course(items[0][0].course_key)
        assert len(retrieved) == NUM_OVERRIDES
        first = items[0]
        assert retrieved[(first[0], 'due')] == first[1]['due']

        # second time is cached
        retrieved = api.get_dates_for_course(items[0][0].course_key)
        assert len(retrieved) == NUM_OVERRIDES

        # third time with new course_id

        course2 = DummyCourse(id='course-v1:testX+tt202+2019')
        course2.save()
        new_items = make_items(course2.id)

        enrollment2 = DummyEnrollment(user=self.user, course=course2)
        enrollment2.save()

        schedule2 = DummySchedule(enrollment=enrollment2, created=datetime(2019, 4, 1), start_date=datetime(2019, 4, 1))
        schedule2.save()

        api.set_dates_for_course(new_items[0][0].course_key, new_items)
        new_retrieved = api.get_dates_for_course(new_items[0][0].course_key)
        assert len(new_retrieved) == NUM_OVERRIDES
        first_id = list(new_retrieved.keys())[0][0]
        last_id = list(retrieved.keys())[0][0]
        assert first_id.course_key != last_id.course_key
        return items

    def test_get_dates_no_schedule(self):
        items = make_items(with_relative=True)
        course_key = items[0][0].course_key
        api.set_dates_for_course(course_key, items)
        retrieved = api.get_dates_for_course(course_key, user=self.user)
        assert len(retrieved) == 6
        self.schedule.delete()
        retrieved = api.get_dates_for_course(course_key, user=self.user, use_cached=False)
        assert len(retrieved) == 3

    def test_get_user_date_no_schedule(self):
        items = make_items()
        course_key = items[0][0].course_key
        api.set_dates_for_course(course_key, items)
        before_override = api.get_dates_for_course(course_key, user=self.user)
        assert len(before_override) == 3

        # Override a date for the user with a relative date, but remove the schedule
        # so that the override can't be applied
        api.set_date_for_block(course_key, items[0][0], 'due', timedelta(days=2), user=self.user)
        self.schedule.delete()

        after_override = api.get_dates_for_course(course_key, user=self.user, use_cached=False)
        assert before_override == after_override

    def test_clear_dates_for_course(self):
        items = self.test_get_dates_for_course()
        keep_date = models.ContentDate.objects.get(location=items[1][0])

        with self.assertNumQueries(1):
            api._clear_dates_for_course(items[0][0].course_key, keep=[keep_date.id])  # pylint: disable=protected-access

        retrieved = api.get_dates_for_course(items[0][0].course_key, use_cached=False)
        self.assertEqual(len(retrieved), 1)
        self.assertEqual(list(retrieved.keys())[0][0], items[1][0])

        with self.assertNumQueries(1):
            api._clear_dates_for_course(items[0][0].course_key)  # pylint: disable=protected-access
        self.assertEqual(api.get_dates_for_course(items[0][0].course_key, use_cached=False), {})

    def test_set_user_override_invalid_block(self):
        items = make_items()
        first = items[0]
        block_id = first[0]
        api.set_dates_for_course(str(block_id.course_key), items)

        with self.assertRaises(api.MissingDateError):
            # can't set a user override for content without a date
            bad_block_id = make_block_id()
            api.set_date_for_block(bad_block_id.course_key, bad_block_id, 'due', datetime(2019, 4, 6), user=self.user)

    @ddt.data(
        (datetime(2019, 4, 6), datetime(2019, 4, 3)),
        (datetime(2019, 4, 6), timedelta(days=-1)),
        (timedelta(days=5), timedelta(days=-1)),
    )
    @ddt.unpack
    def test_set_user_override_invalid_date(self, initial_date, override_date):
        items = make_items()
        first = items[0]
        block_id = first[0]
        items[0][1]['due'] = initial_date
        api.set_dates_for_course(str(block_id.course_key), items)

        with self.assertRaises(api.InvalidDateError):
            api.set_date_for_block(block_id.course_key, block_id, 'due', override_date, user=self.user)

    @ddt.data(
        (datetime(2019, 4, 6), datetime(2019, 4, 10), datetime(2019, 4, 10)),
        (datetime(2019, 4, 6), timedelta(days=3), datetime(2019, 4, 9)),
        (timedelta(days=3), datetime(2019, 4, 10), datetime(2019, 4, 10)),
        (timedelta(days=3), timedelta(days=2), datetime(2019, 4, 6)),
    )
    @ddt.unpack
    def test_set_user_override(self, initial_date, override_date, expected_date):
        items = make_items()
        first = items[0]
        block_id = first[0]
        items[0][1]['due'] = initial_date

        api.set_dates_for_course(str(block_id.course_key), items)

        api.set_date_for_block(block_id.course_key, block_id, 'due', override_date, user=self.user)
        self._clear_caches()
        retrieved = api.get_dates_for_course(block_id.course_key, user=self.user.id)
        assert len(retrieved) == NUM_OVERRIDES
        assert retrieved[block_id, 'due'] == expected_date

        overrides = api.get_overrides_for_block(block_id.course_key, block_id)
        assert len(overrides) == 1
        assert overrides[0] == (self.user.username, 'unknown', expected_date, self.user.email, block_id)

        overrides = list(api.get_overrides_for_user(block_id.course_key, self.user))

    @ddt.data(
        (datetime(2019, 4, 6), datetime(2019, 4, 10), datetime(2019, 4, 10)),
        # The expected date shifts from 4/6 to 4/4 because once it converts to a relative date,
        # it is based off the schedule start and the users schedule start is 4/1
        (datetime(2019, 4, 6), timedelta(days=3), datetime(2019, 4, 4)),
        (timedelta(days=3), datetime(2019, 4, 10), datetime(2019, 4, 10)),
        # Because the relative date is changed for the entire course, the user's date goes
        # from 4/4 to 4/3 because it is based off the schedule start and the users
        # schedule start is 4/1. This is different from when you call set_date_for_block
        # and pass in a user as that will adjust it from the old due date (see test_set_user_override)
        (timedelta(days=3), timedelta(days=2), datetime(2019, 4, 3)),
    )
    @ddt.unpack
    def test_set_date_for_block(self, initial_date, override_date, expected_date):
        items = make_items()
        first = items[0]
        block_id = first[0]
        items[0][1]['due'] = initial_date

        api.set_dates_for_course(str(block_id.course_key), items)
        api.set_date_for_block(block_id.course_key, block_id, 'due', override_date)
        self._clear_caches()
        retrieved = api.get_dates_for_course(block_id.course_key, user=self.user.id)
        assert len(retrieved) == NUM_OVERRIDES
        assert retrieved[block_id, 'due'] == expected_date

    @ddt.data(
        (datetime(2019, 4, 6), datetime(2019, 4, 10), datetime(2019, 4, 10)),
        (datetime(2019, 4, 6), timedelta(days=3), datetime(2019, 4, 9)),
        (timedelta(days=3), datetime(2019, 4, 10), datetime(2019, 4, 10)),
        (timedelta(days=3), timedelta(days=2), datetime(2019, 4, 6)),
    )
    @ddt.unpack
    def test_remove_user_override(self, initial_date, override_date, expected_date):
        items = make_items()
        first = items[0]
        block_id = first[0]
        items[0][1]['due'] = initial_date

        api.set_dates_for_course(str(block_id.course_key), items)

        api.set_date_for_block(block_id.course_key, block_id, 'due', override_date, user=self.user)
        self._clear_caches()
        retrieved = api.get_dates_for_course(block_id.course_key, user=self.user.id)
        assert len(retrieved) == NUM_OVERRIDES
        assert retrieved[block_id, 'due'] == expected_date

        api.set_date_for_block(block_id.course_key, block_id, 'due', None, user=self.user)
        self._clear_caches()
        retrieved = api.get_dates_for_course(block_id.course_key, user=self.user.id)
        assert len(retrieved) == NUM_OVERRIDES
        if isinstance(initial_date, timedelta):
            user_initial_date = self.schedule.start_date + initial_date
        else:
            user_initial_date = initial_date
        assert retrieved[block_id, 'due'] == user_initial_date

    def test_get_date_for_block(self):
        items = make_items()
        course_id = items[0][0].course_key
        api.set_dates_for_course(course_id, items)
        block_id, data = items[0]
        assert api.get_date_for_block(course_id, block_id, user=self.user) == data['due']
        assert api.get_date_for_block(course_id, 'bad', user=self.user) is None

    def test_is_enabled(self):
        items = make_items()
        course_id = items[0][0].course_key
        assert not api.is_enabled_for_course(course_id)
        api.set_dates_for_course(course_id, items)
        assert api.is_enabled_for_course(course_id)

    def test_allow_relative_dates(self):
        course_key = CourseLocator('testX', 'tt101', '2019')
        block1 = make_block_id(course_key)
        date1 = datetime(2019, 3, 22)
        block2 = make_block_id(course_key)
        date2 = datetime(2019, 3, 23)
        date2_override_delta = timedelta(days=10)
        date2_override = date2 + date2_override_delta
        block3 = make_block_id(course_key)
        date3_delta = timedelta(days=1)
        date3 = self.schedule.start_date + date3_delta
        block4 = make_block_id(course_key)
        date4_delta = timedelta(days=2)
        date4 = self.schedule.start_date + date4_delta
        date4_override = datetime(2019, 4, 24)
        items = [
            (block1, {'due': date1}),  # absolute
            (block2, {'due': date2}),  # absolute, to be overwritten by relative date
            (block3, {'due': date3_delta}),  # relative
            (block4, {'due': date4_delta}),  # relative, to be overwritten by absolute date
        ]
        api.set_dates_for_course(course_key, items)
        api.set_date_for_block(course_key, block2, 'due', date2_override_delta, user=self.user)
        api.set_date_for_block(course_key, block4, 'due', date4_override, user=self.user)

        # get_dates_for_course
        dates = [
            ((block1, 'due'), date1),
            ((block2, 'due'), date2),
            ((block3, 'due'), date3),
            ((block4, 'due'), date4),
        ]
        user_dates = [
            ((block1, 'due'), date1),
            ((block2, 'due'), date2_override),
        ]
        assert api.get_dates_for_course(course_key, schedule=self.schedule) == dict(dates)
        with patch('edx_when.api._are_relative_dates_enabled', return_value=False):
            assert api.get_dates_for_course(course_key, schedule=self.schedule) == dict(dates[0:2])
            assert api.get_dates_for_course(course_key, schedule=self.schedule, user=self.user) == dict(user_dates)

        # get_date_for_block
        assert api.get_date_for_block(course_key, block2) == date2
        assert api.get_date_for_block(course_key, block4, user=self.user) == date4_override
        with patch('edx_when.api._are_relative_dates_enabled', return_value=False):
            assert api.get_date_for_block(course_key, block2) == date2
            assert api.get_date_for_block(course_key, block1, user=self.user) == date1
            assert api.get_date_for_block(course_key, block2, user=self.user) == date2_override
            assert api.get_date_for_block(course_key, block4, user=self.user) is None

        # get_overrides_for_block
        block2_overrides = [(self.user.username, 'unknown', date2_override, self.user.email, block2)]
        assert api.get_overrides_for_block(course_key, block2) == block2_overrides

        with patch('edx_when.api._are_relative_dates_enabled', return_value=False):
            assert api.get_overrides_for_block(course_key, block2) == [
                (self.user.username, 'unknown', date2_override, self.user.email, block2)
            ]

        # get_overrides_for_user
        user_overrides = [
            {'location': block4, 'actual_date': date4_override},
            {'location': block2, 'actual_date': date2_override},
        ]
        assert list(api.get_overrides_for_user(course_key, self.user)) == user_overrides
        with patch('edx_when.api._are_relative_dates_enabled', return_value=False):
            assert list(api.get_overrides_for_user(course_key, self.user)) == user_overrides

    def test_get_overrides_for_course(self):
        """Test get_overrides_for_course function with multiple users and blocks."""
        course_key = CourseLocator('testX', 'tt101', '2019')

        # Create additional users
        user2 = User(username='tester2', email='tester2@test.com')
        user2.save()
        user3 = User(username='tester3', email='tester3@test.com')
        user3.save()

        # Create blocks and dates
        block1 = make_block_id(course_key)
        block2 = make_block_id(course_key)
        block3 = make_block_id(course_key)

        date1 = datetime(2019, 3, 22)
        date2 = datetime(2019, 3, 23)
        date3 = datetime(2019, 3, 24)

        override1 = datetime(2019, 4, 1)
        override2 = datetime(2019, 4, 2)
        override3 = datetime(2019, 4, 3)

        # Set up course dates
        items = [
            (block1, {'due': date1}),
            (block2, {'due': date2}),
            (block3, {'due': date3}),
        ]
        api.set_dates_for_course(course_key, items)

        # Set up user overrides
        api.set_date_for_block(course_key, block1, 'due', override1, user=self.user)
        api.set_date_for_block(course_key, block2, 'due', override2, user=user2)
        api.set_date_for_block(course_key, block3, 'due', override3, user=user3)
        api.set_date_for_block(course_key, block1, 'due', override2, user=user2)  # Multiple overrides per user

        # Same user, same block, date changed twice — should only appear once in results
        api.set_date_for_block(course_key, block3, 'due', override1, user=self.user)
        api.set_date_for_block(course_key, block3, 'due', override2, user=self.user)
        # Expected: one entry for (self.user, block3, override2), not two

        # Test get_overrides_for_course
        overrides = api.get_overrides_for_course(course_key)

        # Should return all overrides, but only the latest for each user and block combination
        # Expected format: (username, full_name, email, location, date)
        expected_overrides = [
            (self.user.username, 'unknown', self.user.email, block3, override2),
            (user2.username, 'unknown', user2.email, block1, override2),
            (user2.username, 'unknown', user2.email, block2, override2),
            (user3.username, 'unknown', user3.email, block3, override3),
            (self.user.username, 'unknown', self.user.email, block1, override1),
        ]

        # Sort both lists by username for consistent comparison
        overrides_sorted = sorted(overrides, key=lambda x: x[0])
        expected_sorted = sorted(expected_overrides, key=lambda x: x[0])

        assert overrides_sorted == expected_sorted

        # Make sure we have all overrides, including multiple for same user and block combination
        assert len(overrides) == 5

    def test_get_overrides_for_course_empty(self):
        """Test get_overrides_for_course with no overrides."""
        course_key = CourseLocator('testX', 'tt102', '2019')

        # Create a block with a date but no overrides
        block1 = make_block_id(course_key)
        date1 = datetime(2019, 3, 22)

        items = [(block1, {'due': date1})]
        api.set_dates_for_course(course_key, items)

        # Should return empty list
        overrides = api.get_overrides_for_course(course_key)
        assert not overrides

    def test_get_overrides_for_course_with_profile(self):
        """Test get_overrides_for_course basic functionality."""
        course_key = CourseLocator('testX', 'tt103', '2019')

        # Create block and override
        block1 = make_block_id(course_key)
        date1 = datetime(2019, 3, 22)
        override1 = datetime(2019, 4, 1)

        items = [(block1, {'due': date1})]
        api.set_dates_for_course(course_key, items)
        api.set_date_for_block(course_key, block1, 'due', override1, user=self.user)

        # Test get_overrides_for_course
        overrides = api.get_overrides_for_course(course_key)

        expected_overrides = [
            (self.user.username, 'unknown', self.user.email, block1, override1),
        ]

        assert overrides == expected_overrides

    def test_get_overrides_for_block_format(self):
        """Test get_overrides_for_block returns the correct format."""
        course_key = CourseLocator('testX', 'tt104', '2019')

        # Create additional user
        user2 = User(username='tester2', email='tester2@test.com')
        user2.save()

        # Create block and dates
        block1 = make_block_id(course_key)
        date1 = datetime(2019, 3, 22)
        override1 = datetime(2019, 4, 1)
        override2 = datetime(2019, 4, 2)

        # Set up course date and user overrides
        items = [(block1, {'due': date1})]
        api.set_dates_for_course(course_key, items)
        api.set_date_for_block(course_key, block1, 'due', override1, user=self.user)
        api.set_date_for_block(course_key, block1, 'due', override2, user=user2)

        # Test the function returns the extended format (username, full_name, date, email, location)
        overrides = api.get_overrides_for_block(course_key, block1)
        expected = [
            (user2.username, 'unknown', override2, user2.email, block1),
            (self.user.username, 'unknown', override1, self.user.email, block1),
        ]
        # Sort by username for consistent comparison
        overrides_sorted = sorted(overrides, key=lambda x: x[0])
        expected_sorted = sorted(expected, key=lambda x: x[0])
        assert overrides_sorted == expected_sorted

    def test_relative_date_past_end_date(self):
        course_key = CourseLocator('testX', 'tt101', '2019')
        start_block = make_block_id(course_key, block_type='course')
        start_date = datetime(2019, 3, 15)
        before_end_date_block = make_block_id(course_key)
        before_end_date_delta = timedelta(days=1)
        before_end_date = self.schedule.start_date + before_end_date_delta
        after_end_date_block = make_block_id(course_key)
        after_end_date_delta = timedelta(days=10)
        end_block = make_block_id(course_key, block_type='course')
        end_date = datetime(2019, 4, 4)
        self.schedule.created = datetime(2019, 3, 20)  # set a while back, before the 4/1 start_date
        self.schedule.save()
        items = [
            (start_block, {'start': start_date}),  # start dates are always absolute
            (before_end_date_block, {'due': before_end_date_delta}),  # relative
            (after_end_date_block, {'due': after_end_date_delta}),  # relative
            (end_block, {'end': end_date}),  # end dates are always absolute
        ]
        api.set_dates_for_course(course_key, items)

        dates = [
            ((start_block, 'start'), start_date),
            ((before_end_date_block, 'due'), before_end_date),
            # Because the end date for this block would have been after the course end date,
            # the block will have an end date of the course end date
            ((after_end_date_block, 'due'), end_date),
            ((end_block, 'end'), end_date),
        ]
        assert api.get_dates_for_course(course_key, schedule=self.schedule) == dict(dates)

    def test_relative_date_past_cutoff_date(self):
        course_key = CourseLocator('testX', 'tt101', '2019')
        start_block = make_block_id(course_key, block_type='course')
        start_date = datetime(2019, 3, 15)
        first_block = make_block_id(course_key)
        first_delta = timedelta(days=1)
        second_block = make_block_id(course_key)
        second_delta = timedelta(days=10)
        end_block = make_block_id(course_key, block_type='course')
        end_date = datetime(2019, 4, 20)
        items = [
            (start_block, {'start': start_date}),  # start dates are always absolute
            (first_block, {'due': first_delta}),  # relative
            (second_block, {'due': second_delta}),  # relative
            (end_block, {'end': end_date}),  # end dates are always absolute
        ]
        api.set_dates_for_course(course_key, items)

        # Try one with just enough as a sanity check
        self.schedule.created = end_date - second_delta
        self.schedule.save()
        dates = [
            ((start_block, 'start'), start_date),
            ((first_block, 'due'), self.schedule.start_date + first_delta),
            ((second_block, 'due'), self.schedule.start_date + second_delta),
            ((end_block, 'end'), end_date),
        ]
        assert api.get_dates_for_course(course_key, schedule=self.schedule) == dict(dates)

        self._clear_caches()

        # Now set schedule start date too close to the end date and verify that we no longer get due dates
        self.schedule.created = datetime(2019, 4, 15)
        self.schedule.save()
        dates = [
            ((start_block, 'start'), start_date),
            ((first_block, 'due'), None),
            ((second_block, 'due'), None),
            ((end_block, 'end'), end_date),
        ]
        assert api.get_dates_for_course(course_key, schedule=self.schedule) == dict(dates)

    @ddt.data(*[
        (has_schedule, pass_user_object, pass_schedule, item_count)
        for has_schedule in (True, False)
        for pass_user_object in (True, False)
        for pass_schedule in (True, False)
        for item_count in (1, 5, 25, 100)
    ])
    @ddt.unpack
    def test_get_dates_for_course_query_counts(self, has_schedule, pass_user_object, pass_schedule, item_count):
        if not has_schedule:
            self.schedule.delete()
        items = [
            (make_block_id(self.course.id), {'due': datetime(2020, 1, 1) + timedelta(days=i)})
            for i in range(item_count)
        ]
        api.set_dates_for_course(self.course.id, items)

        user = self.user if pass_user_object else self.user.id
        schedule = self.schedule if pass_schedule and has_schedule else None

        if has_schedule and pass_schedule:
            query_count = 2
        else:
            query_count = 3
        with self.assertNumQueries(query_count):
            dates = api.get_dates_for_course(
                course_id=self.course.id, user=user, schedule=schedule
            )

        # Second time, the request cache eliminates all querying...
        with self.assertNumQueries(0):
            cached_dates = api.get_dates_for_course(
                course_id=self.course.id, user=user, schedule=schedule
            )
            assert dates == cached_dates

        # Now wipe all cache tiers...
        self._clear_caches()

        # No cached values - so will do *all* queries again.
        with self.assertNumQueries(query_count):
            externally_cached_dates = api.get_dates_for_course(
                course_id=self.course.id, user=user, schedule=schedule
            )
            assert dates == externally_cached_dates

        # Finally, force uncached behavior with used_cache=False
        with self.assertNumQueries(query_count):
            uncached_dates = api.get_dates_for_course(
                course_id=self.course.id, user=user, schedule=schedule, use_cached=False
            )
            assert dates == uncached_dates

    def test_set_dates_for_course_query_counts(self):
        items = make_items()

        with self.assertNumQueries(2):  # two for savepoint wrappers
            with patch('edx_when.api.set_date_for_block', return_value=1) as mock_set:
                with patch('edx_when.api._clear_dates_for_course') as mock_clear:
                    api.set_dates_for_course(self.course.id, items)

        self.assertEqual(mock_set.call_count, NUM_OVERRIDES)
        self.assertEqual(
            mock_clear.call_args_list,
            [call(self.course.id, [1] * NUM_OVERRIDES)]
        )

    def test_set_date_for_block_query_counts(self):
        args = (self.course.id, make_block_id(self.course.id), 'due', datetime(2019, 3, 22))

        # Each date we make has:
        #  1 get & 1 create for the date itself
        #  1 get & 1 create for the sub-policy
        with self.assertNumQueries(4):
            api.set_date_for_block(*args)

        # When setting same items, we should only do initial read
        with self.assertNumQueries(1):
            api.set_date_for_block(*args)

    def test_api_view(self):
        """
        This test just for meeting code-coverage.
        """
        response = self.client.get(reverse('course_dates'))
        self.assertEqual(response.status_code, 403)


class TestGetUserDates(TestCase):
    """
    Test cases for the get_user_dates API function.
    """

    def test_get_user_dates_basic(self):
        """
        Test basic functionality of get_user_dates.
        """
        course_id = CourseKey.from_string('course-v1:TestX+Test+2023')
        user_id = 123

        block_key = UsageKey.from_string('block-v1:TestX+Test+2023+type@sequential+block@test')

        policy = models.DatePolicy.objects.create(abs_date=datetime(2023, 1, 15, 10, 0, 0))
        models.ContentDate.objects.create(
            course_id=course_id,
            location=block_key,
            field='due',
            active=True,
            policy=policy,
            block_type='sequential'
        )

        result = api.get_user_dates(course_id, user_id)

        expected_key = (block_key, 'due')
        self.assertIn(expected_key, result)
        self.assertEqual(result[expected_key], datetime(2023, 1, 15, 10, 0, 0))

    def test_get_user_dates_with_user_overrides(self):
        """
        Test get_user_dates with user overrides taking priority.
        """
        course_id = CourseKey.from_string('course-v1:TestX+Test+2023')
        user_id = 123

        block_key = UsageKey.from_string('block-v1:TestX+Test+2023+type@sequential+block@test')

        policy = models.DatePolicy.objects.create(abs_date=datetime(2023, 1, 15, 10, 0, 0))
        content_date = models.ContentDate.objects.create(
            course_id=course_id,
            location=block_key,
            field='due',
            active=True,
            policy=policy,
            block_type='sequential'
        )

        user = User.objects.create(username='testuser', id=user_id)
        models.UserDate.objects.create(
            user=user,
            content_date=content_date,
            abs_date=datetime(2023, 1, 20, 10, 0, 0)
        )

        result = api.get_user_dates(course_id, user_id)

        expected_key = (block_key, 'due')
        self.assertIn(expected_key, result)
        self.assertEqual(result[expected_key], datetime(2023, 1, 20, 10, 0, 0))

    def test_get_user_dates_with_block_type_filter(self):
        """
        Test get_user_dates with block type filtering.
        """
        course_id = CourseKey.from_string('course-v1:TestX+Test+2023')
        user_id = 123

        seq_key = UsageKey.from_string('block-v1:TestX+Test+2023+type@sequential+block@seq1')
        seq_policy = models.DatePolicy.objects.create(abs_date=datetime(2023, 1, 15, 10, 0, 0))
        models.ContentDate.objects.create(
            course_id=course_id,
            location=seq_key,
            field='due',
            active=True,
            policy=seq_policy,
            block_type='sequential'
        )

        seq_2_key = UsageKey.from_string('block-v1:TestX+Test+2023+type@sequential+block@seq2')
        seq_2_policy = models.DatePolicy.objects.create(abs_date=datetime(2023, 1, 16, 10, 0, 0))
        models.ContentDate.objects.create(
            course_id=course_id,
            location=seq_2_key,
            field='due',
            active=True,
            policy=seq_2_policy,
            block_type='vertical'
        )

        result = api.get_user_dates(course_id, user_id, block_types=['sequential'])

        self.assertEqual(len(result), 1)
        self.assertIn((seq_key, 'due'), result)
        self.assertNotIn((seq_2_key, 'due'), result)

    def test_get_user_dates_with_block_keys_filter(self):
        """
        Test get_user_dates with specific block keys filtering.
        """
        course_id = CourseKey.from_string('course-v1:TestX+Test+2023')
        user_id = 123

        block1_key = UsageKey.from_string('block-v1:TestX+Test+2023+type@sequential+block@seq1')
        block1_policy = models.DatePolicy.objects.create(abs_date=datetime(2023, 1, 15, 10, 0, 0))
        models.ContentDate.objects.create(
            course_id=course_id,
            location=block1_key,
            field='due',
            active=True,
            policy=block1_policy,
            block_type='sequential'
        )

        block2_key = UsageKey.from_string('block-v1:TestX+Test+2023+type@sequential+block@seq2')
        block2_policy = models.DatePolicy.objects.create(abs_date=datetime(2023, 1, 16, 10, 0, 0))
        models.ContentDate.objects.create(
            course_id=course_id,
            location=block2_key,
            field='due',
            active=True,
            policy=block2_policy,
            block_type='sequential'
        )

        result = api.get_user_dates(course_id, user_id, block_keys=[block1_key])

        self.assertEqual(len(result), 1)
        self.assertIn((block1_key, 'due'), result)
        self.assertNotIn((block2_key, 'due'), result)

    def test_get_user_dates_with_date_types_filter(self):
        """
        Test get_user_dates with date type filtering.
        """
        course_id = CourseKey.from_string('course-v1:TestX+Test+2023')
        user_id = 123

        block_key = UsageKey.from_string('block-v1:TestX+Test+2023+type@sequential+block@test')

        due_policy = models.DatePolicy.objects.create(abs_date=datetime(2023, 1, 15, 10, 0, 0))
        models.ContentDate.objects.create(
            course_id=course_id,
            location=block_key,
            field='due',
            active=True,
            policy=due_policy,
            block_type='sequential'
        )

        start_policy = models.DatePolicy.objects.create(abs_date=datetime(2023, 1, 10, 10, 0, 0))
        models.ContentDate.objects.create(
            course_id=course_id,
            location=block_key,
            field='start',
            active=True,
            policy=start_policy,
            block_type='sequential'
        )

        result = api.get_user_dates(course_id, user_id, date_types=['due'])

        self.assertEqual(len(result), 1)
        self.assertIn((block_key, 'due'), result)
        self.assertNotIn((block_key, 'start'), result)

    def test_get_user_dates_multiple_filters(self):
        """
        Test get_user_dates with multiple filters combined.
        """
        course_id = CourseKey.from_string('course-v1:TestX+Test+2023')
        user_id = 123

        seq_key = UsageKey.from_string('block-v1:TestX+Test+2023+type@sequential+block@seq1')
        vert_key = UsageKey.from_string('block-v1:TestX+Test+2023+type@vertical+block@vert1')

        seq_due_policy = models.DatePolicy.objects.create(abs_date=datetime(2023, 1, 15, 10, 0, 0))
        models.ContentDate.objects.create(
            course_id=course_id,
            location=seq_key,
            field='due',
            active=True,
            policy=seq_due_policy,
            block_type='sequential'
        )

        seq_start_policy = models.DatePolicy.objects.create(abs_date=datetime(2023, 1, 10, 10, 0, 0))
        models.ContentDate.objects.create(
            course_id=course_id,
            location=seq_key,
            field='start',
            active=True,
            policy=seq_start_policy,
            block_type='sequential'
        )

        vert_due_policy = models.DatePolicy.objects.create(abs_date=datetime(2023, 1, 16, 10, 0, 0))
        models.ContentDate.objects.create(
            course_id=course_id,
            location=vert_key,
            field='due',
            active=True,
            policy=vert_due_policy,
            block_type='vertical'
        )

        result = api.get_user_dates(
            course_id, user_id,
            block_types=['sequential'],
            date_types=['due']
        )

        self.assertEqual(len(result), 1)
        self.assertIn((seq_key, 'due'), result)
        self.assertNotIn((seq_key, 'start'), result)
        self.assertNotIn((vert_key, 'due'), result)

    def test_get_user_dates_inactive_dates_excluded(self):
        """
        Test that inactive content dates are excluded.
        """
        course_id = CourseKey.from_string('course-v1:TestX+Test+2023')
        user_id = 123

        block_key = UsageKey.from_string('block-v1:TestX+Test+2023+type@sequential+block@test')

        policy = models.DatePolicy.objects.create(abs_date=datetime(2023, 1, 15, 10, 0, 0))
        models.ContentDate.objects.create(
            course_id=course_id,
            location=block_key,
            field='due',
            active=False,
            policy=policy,
            block_type='sequential'
        )

        result = api.get_user_dates(course_id, user_id)
        self.assertEqual(len(result), 0)

    @patch('edx_when.api._are_relative_dates_enabled', return_value=True)
    def test_get_user_dates_missing_schedule_error_handled(self, _mock_relative_dates_enabled):
        """
        Test that MissingScheduleError is handled gracefully.

        Relative dates must be enabled, otherwise the rel_date ContentDate is filtered
        out of the query and the resolution path under test is never reached.
        """
        course_id = CourseKey.from_string('course-v1:TestX+Test+2023')
        user_id = 123

        block_key = UsageKey.from_string('block-v1:TestX+Test+2023+type@sequential+block@test')

        policy = models.DatePolicy.objects.create(rel_date=timedelta(days=7))
        models.ContentDate.objects.create(
            course_id=course_id,
            location=block_key,
            field='due',
            active=True,
            policy=policy,
            block_type='sequential'
        )

        result = api.get_user_dates(course_id, user_id)
        self.assertEqual(len(result), 0)

    @patch('edx_when.api._are_relative_dates_enabled', return_value=True)
    def test_get_user_dates_override_missing_schedule_error_handled(self, _mock_relative_dates_enabled):
        """
        A relative user override with no schedule must be skipped, not raise.

        Relative dates must be enabled, otherwise the rel_date ContentDate is filtered
        out of the query and the override branch under test is never reached.
        """
        course_id = CourseKey.from_string('course-v1:TestX+Test+2023')
        user_id = 123

        block_key = UsageKey.from_string('block-v1:TestX+Test+2023+type@sequential+block@test')

        policy = models.DatePolicy.objects.create(rel_date=timedelta(days=7))
        content_date = models.ContentDate.objects.create(
            course_id=course_id,
            location=block_key,
            field='due',
            active=True,
            policy=policy,
            block_type='sequential'
        )

        user = User.objects.create(username='testuser', id=user_id)
        models.UserDate.objects.create(
            user=user,
            content_date=content_date,
            rel_date=timedelta(days=3)
        )

        result = api.get_user_dates(course_id, user_id)
        self.assertEqual(len(result), 0)

    def test_get_user_dates_string_course_key(self):
        """
        Test get_user_dates with string course key.
        """
        course_id_str = 'course-v1:TestX+Test+2023'
        course_id = CourseKey.from_string(course_id_str)
        user_id = 123

        block_key = UsageKey.from_string('block-v1:TestX+Test+2023+type@sequential+block@test')

        policy = models.DatePolicy.objects.create(abs_date=datetime(2023, 1, 15, 10, 0, 0))
        models.ContentDate.objects.create(
            course_id=course_id,
            location=block_key,
            field='due',
            active=True,
            policy=policy,
            block_type='sequential'
        )

        result = api.get_user_dates(course_id_str, user_id)

        expected_key = (block_key, 'due')
        self.assertIn(expected_key, result)

    def test_get_user_dates_string_block_keys(self):
        """
        Test get_user_dates with string block keys in filter.
        """
        course_id = CourseKey.from_string('course-v1:TestX+Test+2023')
        user_id = 123

        block_key_str = 'block-v1:TestX+Test+2023+type@sequential+block@test'
        block_key = UsageKey.from_string(block_key_str)

        policy = models.DatePolicy.objects.create(abs_date=datetime(2023, 1, 15, 10, 0, 0))
        models.ContentDate.objects.create(
            course_id=course_id,
            location=block_key,
            field='due',
            active=True,
            policy=policy,
            block_type='sequential'
        )

        result = api.get_user_dates(course_id, user_id, block_keys=[block_key_str])

        expected_key = (block_key, 'due')
        self.assertIn(expected_key, result)

    def test_get_user_dates_empty_result(self):
        """
        Test get_user_dates with no matching dates.
        """
        course_id = CourseKey.from_string('course-v1:TestX+Test+2023')
        user_id = 123

        result = api.get_user_dates(course_id, user_id)

        self.assertEqual(result, {})

    def test_get_user_dates_latest_user_override(self):
        """
        Test that the latest user override is used when multiple exist.
        """
        course_id = CourseKey.from_string('course-v1:TestX+Test+2023')
        user_id = 123

        block_key = UsageKey.from_string('block-v1:TestX+Test+2023+type@sequential+block@test')

        policy = models.DatePolicy.objects.create(abs_date=datetime(2023, 1, 15, 10, 0, 0))
        content_date = models.ContentDate.objects.create(
            course_id=course_id,
            location=block_key,
            field='due',
            active=True,
            policy=policy,
            block_type='sequential'
        )

        user = User.objects.create(username='testuser', id=user_id)

        older_override = models.UserDate.objects.create(
            user=user,
            content_date=content_date,
            abs_date=datetime(2023, 1, 20, 10, 0, 0)
        )
        older_override.modified = datetime(2023, 1, 1, 10, 0, 0)
        older_override.save()

        newer_override = models.UserDate.objects.create(
            user=user,
            content_date=content_date,
            abs_date=datetime(2023, 1, 25, 10, 0, 0)
        )
        newer_override.modified = datetime(2023, 1, 2, 10, 0, 0)
        newer_override.save()

        older_override.refresh_from_db()
        newer_override.refresh_from_db()
        self.assertLess(older_override.modified, newer_override.modified)

        result = api.get_user_dates(course_id, user_id)

        expected_key = (block_key, 'due')
        self.assertEqual(result[expected_key], datetime(2023, 1, 25, 10, 0, 0))


class ApiWaffleTests(TestCase):
    """
    Tests for edx_when.api waffle usage.

    These are isolated because they have pretty different patch requirements.
    """

    @patch.dict(sys.modules, {'openedx.features.course_experience': Mock()})
    def test_relative_dates_enabled(self):
        # pylint: disable=import-error,import-outside-toplevel
        from openedx.features.course_experience import RELATIVE_DATES_FLAG as mock_flag
        mock_flag.is_enabled.return_value = True
        assert api._are_relative_dates_enabled()  # pylint: disable=protected-access
        assert mock_flag.is_enabled.called

    @patch.dict(sys.modules, {'openedx.features.course_experience': Mock()})
    def test_relative_dates_disabled(self):
        # pylint: disable=import-error,import-outside-toplevel
        from openedx.features.course_experience import RELATIVE_DATES_FLAG as mock_flag
        mock_flag.is_enabled.return_value = False
        assert not api._are_relative_dates_enabled()  # pylint: disable=protected-access
        assert mock_flag.is_enabled.called

    @patch.dict(sys.modules, {'openedx.features.course_experience': None})
    def test_relative_dates_import_error(self):
        assert not api._are_relative_dates_enabled()  # pylint: disable=protected-access


class TestUpdateOrCreateAssignmentsDueDates(TestCase):
    """
    Tests for the update_or_create_assignments_due_dates API function.
    """

    def setUp(self):
        self.course_key = CourseKey.from_string('course-v1:edX+DemoX+Demo_Course')
        self.block_key = UsageKey.from_string(
            'block-v1:edX+DemoX+Demo_Course+type@sequential+block@test1'
        )
        self.due_date = datetime(2024, 12, 31, 23, 59, 59)
        self.assignments = [
            Assignment(
                title='Test Assignment',
                date=self.due_date,
                block_key=self.block_key,
                subsection_name='Test Subsection',
            )
        ]

    def test_update_assignment_dates_new_records(self):
        """
        Test inserting new records when missing.
        """
        api.update_or_create_assignments_due_dates(self.course_key, self.assignments)

        content_date = models.ContentDate.objects.get(
            course_id=self.course_key,
            location=self.block_key
        )
        self.assertEqual(content_date.assignment_title, 'Test Assignment')
        self.assertEqual(content_date.subsection_name, 'Test Subsection')
        # block_type stores the structural XBlock type, taken from block_key.
        self.assertEqual(content_date.block_type, 'sequential')
        self.assertEqual(content_date.policy.abs_date, self.due_date)
        self.assertTrue(content_date.active)

    def test_update_assignment_dates_existing_records(self):
        """
        Test updating existing records when values differ.
        """
        existing_policy = models.DatePolicy.objects.create(
            abs_date=datetime(2024, 6, 1)
        )
        models.ContentDate.objects.create(
            course_id=self.course_key,
            location=self.block_key,
            field='due',
            block_type='sequential',
            policy=existing_policy,
            assignment_title='Old Title',
            course_name=self.course_key.course,
            subsection_name='Old Title'
        )
        new_assignment = Assignment(
            title='Updated Assignment',
            date=self.due_date,
            block_key=self.block_key,
            subsection_name='Updated Subsection',
        )

        api.update_or_create_assignments_due_dates(self.course_key, [new_assignment])

        content_date = models.ContentDate.objects.get(
            course_id=self.course_key,
            location=self.block_key
        )
        self.assertEqual(content_date.assignment_title, 'Updated Assignment')
        self.assertEqual(content_date.subsection_name, 'Updated Subsection')
        self.assertEqual(content_date.policy.abs_date, self.due_date)
        # No duplicate ContentDate row created for the same (course, location, field).
        self.assertEqual(models.ContentDate.objects.filter(location=self.block_key).count(), 1)

    def test_assignment_with_null_date(self):
        """
        Test handling assignments with null dates (no existing row).
        """
        null_date_assignment = Assignment(
            title='Null Date Assignment',
            date=None,
            block_key=self.block_key,
        )
        api.update_or_create_assignments_due_dates(self.course_key, [null_date_assignment])

        content_date_exists = models.ContentDate.objects.filter(
            course_id=self.course_key,
            location=self.block_key
        ).exists()
        self.assertFalse(content_date_exists)

    def test_existing_row_with_null_date_is_left_unchanged(self):
        """
        A null-date assignment must not modify or remove an existing ContentDate row.
        """
        existing_policy = models.DatePolicy.objects.create(abs_date=self.due_date)
        models.ContentDate.objects.create(
            course_id=self.course_key,
            location=self.block_key,
            field='due',
            block_type='sequential',
            policy=existing_policy,
            assignment_title='Keep Me',
            course_name=self.course_key.course,
        )
        null_date_assignment = Assignment(
            title='Null Date Assignment',
            date=None,
            block_key=self.block_key,
        )

        api.update_or_create_assignments_due_dates(self.course_key, [null_date_assignment])

        content_date = models.ContentDate.objects.get(location=self.block_key)
        self.assertEqual(content_date.assignment_title, 'Keep Me')
        self.assertEqual(content_date.policy.abs_date, self.due_date)

    def test_assignment_with_missing_metadata(self):
        """
        Test handling assignments with missing metadata (no title).
        """
        assignment = Assignment(
            title='',
            date=self.due_date,
            block_key=self.block_key,
        )
        api.update_or_create_assignments_due_dates(self.course_key, [assignment])

        content_date_exists = models.ContentDate.objects.filter(
            course_id=self.course_key,
            location=self.block_key
        ).exists()
        self.assertFalse(content_date_exists)

    def test_multiple_assignments(self):
        """
        Test processing multiple assignments.
        """
        assignment1 = Assignment(
            title='Assignment 1',
            date=self.due_date,
            block_key=self.block_key,
        )

        assignment2 = Assignment(
            title='Assignment 2',
            date=datetime(2025, 1, 15),
            block_key=UsageKey.from_string(
                'block-v1:edX+DemoX+Demo_Course+type@sequential+block@test2'
            ),
        )
        api.update_or_create_assignments_due_dates(self.course_key, [assignment1, assignment2])
        self.assertEqual(models.ContentDate.objects.count(), 2)

    def test_empty_assignments_list(self):
        """
        Test handling empty assignments list.
        """
        api.update_or_create_assignments_due_dates(self.course_key, [])
        self.assertEqual(models.ContentDate.objects.count(), 0)

    def test_reuses_existing_date_policy_no_duplicates(self):
        """
        Existing DatePolicy rows with matching values are reused, never duplicated.

        Simulates DatePolicy rows left over from a prior race and asserts the function
        reuses one of them instead of creating another (regression for the get_or_create race).
        """
        models.DatePolicy.objects.create(abs_date=self.due_date)
        models.DatePolicy.objects.create(abs_date=self.due_date)

        api.update_or_create_assignments_due_dates(self.course_key, self.assignments)

        # No third DatePolicy created; the existing (lowest-id) one is reused.
        self.assertEqual(models.DatePolicy.objects.filter(abs_date=self.due_date).count(), 2)
        content_date = models.ContentDate.objects.get(location=self.block_key)
        self.assertEqual(content_date.policy.abs_date, self.due_date)

    def test_atomic_rollback_on_failure(self):
        """
        A failure mid-loop rolls back the whole batch (single transaction boundary).
        """
        second_date = datetime(2025, 1, 15)
        assignment1 = self.assignments[0]
        assignment2 = Assignment(
            title='Assignment 2',
            date=second_date,
            block_key=UsageKey.from_string(
                'block-v1:edX+DemoX+Demo_Course+type@sequential+block@test2'
            ),
        )

        def fake_set_policy(date_kwargs, content_date):
            if date_kwargs.get('abs_date') == second_date:
                raise RuntimeError('boom')
            content_date.policy = models.DatePolicy.objects.create(**date_kwargs)

        with patch('edx_when.api._set_content_date_policy', side_effect=fake_set_policy):
            with self.assertRaises(RuntimeError):
                api.update_or_create_assignments_due_dates(
                    self.course_key, [assignment1, assignment2]
                )

        # First assignment's write must have been rolled back.
        self.assertEqual(models.ContentDate.objects.count(), 0)
        self.assertEqual(models.DatePolicy.objects.count(), 0)


class TestAssignmentValidation(SimpleTestCase):
    """
    Tests for the Assignment dataclass __post_init__ validation.
    """

    block_key = UsageKey.from_string(
        'block-v1:edX+DemoX+Demo_Course+type@sequential+block@test1'
    )

    def test_accepts_datetime_and_none_date(self):
        """
        Both a datetime and None are valid dates.
        """
        due_date = datetime(2024, 12, 31, 23, 59, 59)

        self.assertEqual(Assignment(title='T', date=due_date, block_key=self.block_key).date, due_date)
        self.assertIsNone(Assignment(title='T', date=None, block_key=self.block_key).date)

    def test_rejects_non_datetime_date(self):
        """
        A date that is neither a datetime nor None raises TypeError.
        """
        with self.assertRaises(TypeError) as ctx:
            Assignment(title='T', date='2024-12-31', block_key=self.block_key)

        self.assertEqual(str(ctx.exception), 'date must be a datetime object or None')

    def test_rejects_non_usage_key_block_key(self):
        """
        A block_key that is not a UsageKey raises TypeError, even when serialized.
        """
        with self.assertRaises(TypeError) as ctx:
            Assignment(title='T', date=None, block_key=str(self.block_key))

        self.assertEqual(str(ctx.exception), 'block_key must be a UsageKey object')


class TestResolvePolicyDates(TestCase):
    """
    Tests for the _resolve_policy_dates helper.
    """

    def setUp(self):
        super().setUp()
        self.course_key = CourseLocator('testX', 'tt101', '2019')

    def test_absolute_date(self):
        block_key = make_block_id(self.course_key)
        policy = models.DatePolicy.objects.create(abs_date=datetime(2023, 1, 15))
        content_date = models.ContentDate.objects.create(
            course_id=self.course_key, location=block_key, field='due',
            active=True, policy=policy, block_type='sequential'
        )

        result, policies = api._resolve_policy_dates([content_date])  # pylint: disable=protected-access

        assert result == {(block_key, 'due'): datetime(2023, 1, 15)}
        assert policies == {content_date.id: (block_key, 'due')}

    def test_relative_date_with_schedule(self):
        block_key = make_block_id(self.course_key)
        policy = models.DatePolicy.objects.create(rel_date=timedelta(days=7))
        content_date = models.ContentDate.objects.create(
            course_id=self.course_key, location=block_key, field='due',
            active=True, policy=policy, block_type='sequential'
        )
        schedule = Mock(start_date=datetime(2023, 1, 1), created=datetime(2023, 1, 1))

        result, _ = api._resolve_policy_dates([content_date], schedule=schedule)  # pylint: disable=protected-access

        assert result == {(block_key, 'due'): datetime(2023, 1, 8)}

    def test_relative_date_without_schedule_skipped(self):
        block_key = make_block_id(self.course_key)
        policy = models.DatePolicy.objects.create(rel_date=timedelta(days=7))
        content_date = models.ContentDate.objects.create(
            course_id=self.course_key, location=block_key, field='due',
            active=True, policy=policy, block_type='sequential'
        )

        result, _ = api._resolve_policy_dates([content_date])  # pylint: disable=protected-access

        assert not result

    def test_empty_content_dates(self):
        result, policies = api._resolve_policy_dates([])  # pylint: disable=protected-access
        assert not result
        assert not policies


class TestGetUserDatesSelfPaced(TestCase):
    """
    Tests for get_user_dates, focusing on schedule-driven (self-paced) behaviour.
    """

    def setUp(self):
        super().setUp()
        self.course_key = CourseLocator('testX', 'tt101', '2019')
        self.user = User(username='tester', email='tester@test.com')
        self.user.save()

        dummy_schedule_patcher = patch('edx_when.utils.Schedule', DummySchedule)
        dummy_schedule_patcher.start()
        self.addCleanup(dummy_schedule_patcher.stop)

        relative_dates_patcher = patch('edx_when.api._are_relative_dates_enabled', return_value=True)
        relative_dates_patcher.start()
        self.addCleanup(relative_dates_patcher.stop)
        self.addCleanup(RequestCache.clear_all_namespaces)

    def _make_enrollment_with_schedule(self, start_date, created=None):
        """Create a DummyCourse/Enrollment/Schedule chain for self.user."""
        course = DummyCourse(id=self.course_key)
        course.save()
        enrollment = DummyEnrollment(user=self.user, course=course)
        enrollment.save()
        schedule = DummySchedule(
            enrollment=enrollment,
            start_date=start_date,
            created=created or start_date,
        )
        schedule.save()
        return schedule

    def test_relative_date_resolved_when_schedule_exists(self):
        block_key = make_block_id(self.course_key)
        policy = models.DatePolicy.objects.create(rel_date=timedelta(days=7))
        models.ContentDate.objects.create(
            course_id=self.course_key, location=block_key, field='due',
            active=True, policy=policy, block_type='sequential'
        )
        self._make_enrollment_with_schedule(start_date=datetime(2023, 1, 1))

        result = api.get_user_dates(self.course_key, self.user.id)

        assert result == {(block_key, 'due'): datetime(2023, 1, 8)}

    def test_relative_date_skipped_without_schedule(self):
        block_key = make_block_id(self.course_key)
        policy = models.DatePolicy.objects.create(rel_date=timedelta(days=7))
        models.ContentDate.objects.create(
            course_id=self.course_key, location=block_key, field='due',
            active=True, policy=policy, block_type='sequential'
        )

        result = api.get_user_dates(self.course_key, self.user.id)

        assert not result

    def test_user_override_takes_priority_over_relative_date(self):
        block_key = make_block_id(self.course_key)
        policy = models.DatePolicy.objects.create(rel_date=timedelta(days=7))
        content_date = models.ContentDate.objects.create(
            course_id=self.course_key, location=block_key, field='due',
            active=True, policy=policy, block_type='sequential'
        )
        self._make_enrollment_with_schedule(start_date=datetime(2023, 1, 1))

        override_date = datetime(2023, 1, 30)
        models.UserDate.objects.create(user=self.user, content_date=content_date, abs_date=override_date)

        result = api.get_user_dates(self.course_key, self.user.id)

        assert result[(block_key, 'due')] == override_date


class TestGetLocationsWithDueDates(TestCase):
    """
    Tests for get_locations_with_due_dates.
    """

    def setUp(self):
        super().setUp()
        self.course_key = CourseLocator('testX', 'tt101', '2019')

    def test_returns_locations_with_active_due_dates(self):
        block_key = make_block_id(self.course_key)
        policy = models.DatePolicy.objects.create(abs_date=datetime(2023, 1, 15))
        models.ContentDate.objects.create(
            course_id=self.course_key, location=block_key, field='due',
            active=True, policy=policy, block_type='sequential'
        )

        result = api.get_locations_with_due_dates(self.course_key)

        assert block_key in result

    def test_excludes_inactive_due_dates(self):
        block_key = make_block_id(self.course_key)
        policy = models.DatePolicy.objects.create(abs_date=datetime(2023, 1, 15))
        models.ContentDate.objects.create(
            course_id=self.course_key, location=block_key, field='due',
            active=False, policy=policy, block_type='sequential'
        )

        result = api.get_locations_with_due_dates(self.course_key)

        assert block_key not in result

    def test_excludes_non_due_fields(self):
        block_key = make_block_id(self.course_key)
        policy = models.DatePolicy.objects.create(abs_date=datetime(2023, 1, 15))
        models.ContentDate.objects.create(
            course_id=self.course_key, location=block_key, field='start',
            active=True, policy=policy, block_type='sequential'
        )

        result = api.get_locations_with_due_dates(self.course_key)

        assert block_key not in result

    def test_accepts_string_course_key(self):
        result = api.get_locations_with_due_dates(str(self.course_key))
        assert isinstance(result, set)


class TestGetUserDatesRelativeDates(TestCase):
    """
    Tests for get_user_dates relative-date handling: course end cap, self-paced cutoff,
    and the _are_relative_dates_enabled toggle. These exercise the case where caller
    filters (date_types/block_types) would otherwise hide the course end row needed to
    compute the cap/cutoff.
    """

    def setUp(self):
        super().setUp()
        self.course_key = CourseKey.from_string('course-v1:TestX+Test+2023')
        self.course = DummyCourse(id=self.course_key)
        self.course.save()
        self.user = User.objects.create(username='rel-tester')
        self.enrollment = DummyEnrollment(user=self.user, course=self.course)
        self.enrollment.save()

        schedule_patcher = patch('edx_when.utils.Schedule', DummySchedule)
        schedule_patcher.start()
        self.addCleanup(schedule_patcher.stop)

        relative_dates_patcher = patch('edx_when.api._are_relative_dates_enabled', return_value=True)
        relative_dates_patcher.start()
        self.addCleanup(relative_dates_patcher.stop)
        self.addCleanup(RequestCache.clear_all_namespaces)
        self.addCleanup(TieredCache.dangerous_clear_all_tiers)

        self.due_block = make_block_id(self.course_key, block_type='sequential')
        self.end_block = make_block_id(self.course_key, block_type='course')

    def _make_schedule(self, start_date, created):
        DummySchedule(enrollment=self.enrollment, start_date=start_date, created=created).save()

    def _make_relative_due(self, rel_date):
        models.ContentDate.objects.create(
            course_id=self.course_key, location=self.due_block, field='due', active=True,
            block_type='sequential', policy=models.DatePolicy.objects.create(rel_date=rel_date),
        )

    def _make_course_end(self, end_date):
        models.ContentDate.objects.create(
            course_id=self.course_key, location=self.end_block, field='end', active=True,
            block_type='course', policy=models.DatePolicy.objects.create(abs_date=end_date),
        )

    def test_due_filter_still_applies_course_end_cap(self):
        """
        A relative due date is capped at the course end even when date_types=['due']
        excludes the course end row from the returned/queried set.
        """
        self._make_relative_due(timedelta(days=100))
        self._make_course_end(datetime(2023, 1, 20))
        # created long ago (passes cutoff), schedule started 2023-01-01.
        self._make_schedule(start_date=datetime(2023, 1, 1), created=datetime(2022, 1, 1))

        result = api.get_user_dates(self.course_key, self.user.id, date_types=['due'])

        # start (2023-01-01) + 100d = 2023-04-11, capped to the course end 2023-01-20.
        assert result == {(self.due_block, 'due'): datetime(2023, 1, 20)}

    def test_due_filter_still_applies_course_cutoff(self):
        """
        A learner who enrolled after the cutoff gets no relative due date, even when
        date_types=['due'] excludes the course end row.
        """
        self._make_relative_due(timedelta(days=10))
        self._make_course_end(datetime(2023, 1, 20))
        # cutoff = end (2023-01-20) - 10d = 2023-01-10; created 2023-01-15 is past it.
        self._make_schedule(start_date=datetime(2023, 1, 1), created=datetime(2023, 1, 15))

        result = api.get_user_dates(self.course_key, self.user.id, date_types=['due'])

        assert result == {(self.due_block, 'due'): None}

    def test_relative_due_returned_when_relative_dates_enabled(self):
        """
        With relative dates enabled and no course end, the resolved relative due date is returned.
        """
        self._make_relative_due(timedelta(days=7))
        self._make_schedule(start_date=datetime(2023, 1, 1), created=datetime(2023, 1, 1))

        result = api.get_user_dates(self.course_key, self.user.id, date_types=['due'])

        assert result == {(self.due_block, 'due'): datetime(2023, 1, 8)}

    def test_relative_due_skipped_when_relative_dates_disabled(self):
        """
        With relative dates disabled for the course, relative ContentDate rows are ignored.
        """
        self._make_relative_due(timedelta(days=7))
        self._make_schedule(start_date=datetime(2023, 1, 1), created=datetime(2023, 1, 1))

        with patch('edx_when.api._are_relative_dates_enabled', return_value=False):
            result = api.get_user_dates(self.course_key, self.user.id, date_types=['due'])

        assert not result

    def _assert_due_date(self, expected_date):
        """Check the learner's due date in both APIs that resolve it."""
        dates = api.get_dates_for_course(self.course_key, user=self.user, use_cached=False)
        assert dates[(self.due_block, 'due')] == expected_date
        assert api.get_user_dates(self.course_key, self.user.id)[(self.due_block, 'due')] == expected_date

    def test_removed_override_is_capped_at_course_end(self):
        """
        After an override is removed, the relative due date is still capped at the course end.
        """
        self._make_relative_due(timedelta(days=100))
        self._make_course_end(datetime(2023, 1, 20))
        self._make_schedule(start_date=datetime(2023, 1, 1), created=datetime(2022, 1, 1))
        api.set_date_for_block(self.course_key, self.due_block, 'due', datetime(2023, 5, 1), user=self.user)
        self._assert_due_date(datetime(2023, 5, 1))

        api.set_date_for_block(self.course_key, self.due_block, 'due', None, user=self.user)

        self._assert_due_date(datetime(2023, 1, 20))

    def test_removed_override_respects_course_cutoff(self):
        """
        After an override is removed, a learner who enrolled past the cutoff has no due date again.
        """
        self._make_relative_due(timedelta(days=10))
        self._make_course_end(datetime(2023, 1, 20))
        self._make_schedule(start_date=datetime(2023, 1, 1), created=datetime(2023, 1, 15))
        api.set_date_for_block(self.course_key, self.due_block, 'due', datetime(2023, 1, 18), user=self.user)
        self._assert_due_date(datetime(2023, 1, 18))

        api.set_date_for_block(self.course_key, self.due_block, 'due', None, user=self.user)

        self._assert_due_date(None)


class TestOverrideDeduplication(TestCase):
    """
    Tests that override lookups keep only the most recently modified UserDate row.

    ``set_date_for_block`` appends a new UserDate row per override, so several rows can
    exist for the same user/block pair.
    """

    def setUp(self):
        super().setUp()
        self.course_id = CourseKey.from_string('course-v1:testX+tt105+2019')
        self.block_key = make_block_id(self.course_id)
        self.user = User.objects.create(username='dedup-tester', email='dedup@test.com')
        self.content_date = models.ContentDate.objects.create(
            course_id=self.course_id,
            location=self.block_key,
            field='due',
            active=True,
            policy=models.DatePolicy.objects.create(abs_date=datetime(2019, 3, 22)),
            block_type=self.block_key.block_type,
        )
        self.older_date = datetime(2019, 4, 1)
        self.newer_date = datetime(2019, 4, 2)
        older = self._make_override(self.older_date, datetime(2019, 5, 1))
        newer = self._make_override(self.newer_date, datetime(2019, 5, 2))
        assert older.modified < newer.modified

    def _make_override(self, abs_date, modified):
        """Create a UserDate with an explicit ``modified`` timestamp."""
        override = models.UserDate.objects.create(
            user=self.user, content_date=self.content_date, abs_date=abs_date
        )
        override.modified = modified
        override.save()
        override.refresh_from_db()
        return override

    def test_get_overrides_for_block_keeps_latest_per_user(self):
        overrides = api.get_overrides_for_block(self.course_id, self.block_key)
        assert overrides == [
            (self.user.username, 'unknown', self.newer_date, self.user.email, self.block_key)
        ]

    def test_get_overrides_for_user_keeps_latest_per_block(self):
        overrides = list(api.get_overrides_for_user(self.course_id, self.user))
        assert overrides == [{'location': self.block_key, 'actual_date': self.newer_date}]

    def test_removed_override_is_not_listed(self):
        """
        A learner whose override was removed is not listed, while other learners' overrides are.
        """
        other_user = User.objects.create(username='extended-tester', email='extended@test.com')
        api.set_date_for_block(self.course_id, self.block_key, 'due', self.newer_date, user=other_user)

        api.set_date_for_block(self.course_id, self.block_key, 'due', None, user=self.user)

        assert api.get_overrides_for_block(self.course_id, self.block_key) == [
            (other_user.username, 'unknown', self.newer_date, other_user.email, self.block_key)
        ]
        assert api.get_overrides_for_course(self.course_id) == [
            (other_user.username, 'unknown', other_user.email, self.block_key, self.newer_date)
        ]
        assert not list(api.get_overrides_for_user(self.course_id, self.user))


class TestSyncUserDates(TestCase):
    """
    Tests for sync_user_dates and delete_user_dates.
    """

    def setUp(self):
        super().setUp()
        self.course_id = CourseKey.from_string('course-v1:testX+tt106+2019')
        self.course_block = self.course_id.make_usage_key('course', 'course')
        self.user = User.objects.create(username='sync-tester', email='sync@test.com')
        self.other_user = User.objects.create(username='other-tester', email='other@test.com')
        self.policy = models.DatePolicy.objects.create(abs_date=datetime(2019, 3, 22))

        self.course_start = self._content_date(self.course_block, 'start')
        self.course_end = self._content_date(self.course_block, 'end')
        self.homework = make_block_id(self.course_id)
        self.homework_due = self._content_date(self.homework, 'due')
        self.exam = make_block_id(self.course_id)
        self.exam_due = self._content_date(self.exam, 'due')
        self.homework_component = make_block_id(self.course_id, block_type='problem')
        self.addCleanup(RequestCache.clear_all_namespaces)
        self.addCleanup(TieredCache.dangerous_clear_all_tiers)

    def _content_date(self, location, field, active=True):
        """Create a ContentDate of the test course."""
        return models.ContentDate.objects.create(
            course_id=self.course_id,
            location=location,
            field=field,
            active=active,
            policy=self.policy,
            block_type=location.block_type,
        )

    def _user_dates(self, user=None):
        """Return {content_date_id: UserDate} for the user in the test course."""
        return {
            user_date.content_date_id: user_date
            for user_date in models.UserDate.objects.filter(user=user or self.user)
        }

    def test_creates_metadata_rows(self):
        """
        Test that course dates and visible assignments get metadata-only rows.
        """
        created = api.sync_user_dates(self.course_id, self.user.id, [
            api.UserAssignment(self.homework, str(self.homework_component)),
            api.UserAssignment(self.exam, is_content_gated=True),
            api.UserAssignment(make_block_id(self.course_id)),
        ])

        user_dates = self._user_dates()
        assert created == (4, 0, 0)
        assert set(user_dates) == {
            self.course_start.id, self.course_end.id, self.homework_due.id, self.exam_due.id
        }
        assert user_dates[self.course_start.id].first_component_block_id == self.course_block
        assert user_dates[self.homework_due.id].first_component_block_id == self.homework_component
        assert user_dates[self.exam_due.id].first_component_block_id is None
        assert user_dates[self.exam_due.id].is_content_gated
        assert not user_dates[self.exam_due.id].learner_has_access
        for user_date in user_dates.values():
            assert (user_date.abs_date, user_date.rel_date, user_date.actor) == (None, None, None)
        assert not models.UserDate.objects.filter(user=self.other_user).exists()

    def test_skips_start_dates_of_other_blocks(self):
        """
        Test that a start date gets a row only when it is the start of the course itself.
        """
        chapter_start = self._content_date(make_block_id(self.course_id, block_type='chapter'), 'start')

        api.sync_user_dates(self.course_id, self.user.id, [])

        assert chapter_start.id not in self._user_dates()

    def test_skips_inactive_content_dates(self):
        """
        Test that inactive ContentDates get no row.
        """
        self.exam_due.active = False
        self.exam_due.save()

        api.sync_user_dates(self.course_id, self.user.id, [api.UserAssignment(self.exam)])

        assert self.exam_due.id not in self._user_dates()

    def test_sync_is_idempotent(self):
        """
        Test that syncing an unchanged state writes nothing.
        """
        assignments = [api.UserAssignment(self.homework, self.homework_component)]
        api.sync_user_dates(self.course_id, self.user.id, assignments)

        assert api.sync_user_dates(self.course_id, self.user.id, assignments) == (0, 0, 0)

    def test_updates_metadata_and_keeps_override_dates(self):
        """
        Test that metadata is updated on every row, including overrides, without touching dates.
        """
        api.sync_user_dates(self.course_id, self.user.id, [api.UserAssignment(self.homework)])
        override = models.UserDate.objects.create(
            user=self.user, content_date=self.exam_due, abs_date=datetime(2019, 4, 1), actor=self.other_user,
        )
        modified = override.modified

        result = api.sync_user_dates(self.course_id, self.user.id, [
            api.UserAssignment(self.homework, self.homework_component, is_content_gated=True),
            api.UserAssignment(self.exam, self.homework_component),
        ])

        override.refresh_from_db()
        homework = self._user_dates()[self.homework_due.id]
        assert result == (0, 2, 0)
        assert models.UserDate.objects.filter(user=self.user, content_date=self.exam_due).count() == 1
        assert override.first_component_block_id == self.homework_component
        assert override.abs_date == datetime(2019, 4, 1)
        assert override.modified == modified
        assert homework.first_component_block_id == self.homework_component
        assert homework.is_content_gated

    def test_deletes_stale_metadata_rows_and_keeps_overrides(self):
        """
        Test that rows for assignments the learner lost are deleted unless they hold an override.
        """
        api.sync_user_dates(self.course_id, self.user.id, [api.UserAssignment(self.homework)])
        extension = models.UserDate.objects.create(
            user=self.user, content_date=self.exam_due, abs_date=datetime(2019, 4, 1), actor=self.other_user,
        )
        reset = models.UserDate.objects.create(user=self.user, content_date=self.exam_due, actor=self.other_user)

        result = api.sync_user_dates(self.course_id, self.user.id, [])

        remaining = set(models.UserDate.objects.filter(user=self.user).values_list('id', flat=True))
        assert result == (0, 0, 1)
        assert remaining == {
            self._user_dates()[self.course_start.id].id,
            self._user_dates()[self.course_end.id].id,
            extension.id,
            reset.id,
        }

    def test_accepts_string_course_key(self):
        """
        Test that the course key may be passed as a string.
        """
        api.sync_user_dates(str(self.course_id), self.user.id, [api.UserAssignment(self.homework)])

        assert self.homework_due.id in self._user_dates()

    def test_delete_user_dates_keeps_overrides(self):
        """
        Test that only the learner's metadata-only rows in the course are deleted.
        """
        api.sync_user_dates(self.course_id, self.user.id, [api.UserAssignment(self.homework)])
        api.sync_user_dates(self.course_id, self.other_user.id, [api.UserAssignment(self.homework)])
        extension = models.UserDate.objects.create(
            user=self.user, content_date=self.exam_due, abs_date=datetime(2019, 4, 1), actor=self.other_user,
        )

        deleted = api.delete_user_dates(str(self.course_id), self.user.id)

        assert deleted == 3
        assert list(models.UserDate.objects.filter(user=self.user)) == [extension]
        assert models.UserDate.objects.filter(user=self.other_user).count() == 3

    def test_metadata_rows_are_not_overrides(self):
        """
        Test that metadata-only rows are neither listed as overrides nor change the learner's dates.
        """
        api.sync_user_dates(self.course_id, self.user.id, [api.UserAssignment(self.homework)])

        assert not api.get_overrides_for_course(self.course_id)
        assert not api.get_overrides_for_block(self.course_id, self.homework)
        assert not list(api.get_overrides_for_user(self.course_id, self.user))
        assert api.get_user_dates(self.course_id, self.user.id)[(self.homework, 'due')] == datetime(2019, 3, 22)
        assert api.get_dates_for_course(
            self.course_id, user=self.user, use_cached=False
        )[(self.homework, 'due')] == datetime(2019, 3, 22)

    def test_override_wins_over_metadata_row(self):
        """
        Test that an override created after the metadata row is still returned as the learner's date.
        """
        api.sync_user_dates(self.course_id, self.user.id, [api.UserAssignment(self.homework)])
        api.set_date_for_block(
            self.course_id, self.homework, 'due', datetime(2019, 4, 1), user=self.user, actor=self.other_user
        )

        assert api.get_user_dates(self.course_id, self.user.id)[(self.homework, 'due')] == datetime(2019, 4, 1)
        assert api.get_overrides_for_course(self.course_id) == [
            (self.user.username, 'unknown', self.user.email, self.homework, datetime(2019, 4, 1))
        ]

    def test_override_saved_before_metadata_row_wins(self):
        """
        Test that an override keeps its priority when it was made just before the metadata-only row,
        i.e. when it is saved while the sync is running.
        """
        api.sync_user_dates(self.course_id, self.user.id, [api.UserAssignment(self.homework)])
        override = models.UserDate.objects.create(
            user=self.user, content_date=self.homework_due, abs_date=datetime(2019, 4, 1), actor=self.other_user,
        )
        metadata_row = models.UserDate.objects.exclude(id=override.id).get(content_date=self.homework_due)
        models.UserDate.objects.filter(id=override.id).update(modified=metadata_row.created - timedelta(seconds=1))

        assert api.get_user_dates(self.course_id, self.user.id)[(self.homework, 'due')] == datetime(2019, 4, 1)
        assert api.get_dates_for_course(
            self.course_id, user=self.user, use_cached=False
        )[(self.homework, 'due')] == datetime(2019, 4, 1)
        assert len(api.get_overrides_for_course(self.course_id)) == 1

    def test_metadata_rows_keep_relative_date_capped(self):
        """
        Test that a metadata-only row leaves a relative due date capped at the course end.
        """
        self.homework_due.policy = models.DatePolicy.objects.create(rel_date=timedelta(days=100))
        self.homework_due.save()
        enrollment = DummyEnrollment.objects.create(
            user=self.user, course=DummyCourse.objects.create(id=self.course_id)
        )
        DummySchedule.objects.create(
            enrollment=enrollment, start_date=datetime(2019, 1, 1), created=datetime(2018, 1, 1)
        )
        api.sync_user_dates(self.course_id, self.user.id, [api.UserAssignment(self.homework)])

        with patch('edx_when.utils.Schedule', DummySchedule), \
                patch('edx_when.api._are_relative_dates_enabled', return_value=True):
            dates = api.get_dates_for_course(self.course_id, user=self.user, use_cached=False)
            user_dates = api.get_user_dates(self.course_id, self.user.id)

        # start (2019-01-01) + 100d = 2019-04-11, capped to the course end 2019-03-22.
        assert dates[(self.homework, 'due')] == datetime(2019, 3, 22)
        assert user_dates[(self.homework, 'due')] == datetime(2019, 3, 22)

    def test_override_applies_again_after_reenrollment(self):
        """
        Test that an override survives unenrollment and has priority after the learner enrolls again.
        """
        assignments = [api.UserAssignment(self.homework)]
        api.sync_user_dates(self.course_id, self.user.id, assignments)
        api.set_date_for_block(self.course_id, self.homework, 'due', datetime(2019, 4, 1), user=self.user)

        api.delete_user_dates(self.course_id, self.user.id)
        api.sync_user_dates(self.course_id, self.user.id, assignments)

        assert api.get_user_dates(self.course_id, self.user.id)[(self.homework, 'due')] == datetime(2019, 4, 1)

    def test_query_count_does_not_depend_on_assignments(self):
        """
        Test that the number of queries is the same for one assignment and for many.
        """
        assignments = [api.UserAssignment(self.homework)]
        for _ in range(20):
            block_key = make_block_id(self.course_id)
            self._content_date(block_key, 'due')
            assignments.append(api.UserAssignment(block_key))

        # ContentDates, UserDates, bulk insert and the savepoint
        with self.assertNumQueries(5):
            api.sync_user_dates(self.course_id, self.other_user.id, assignments[:1])
        with self.assertNumQueries(5):
            api.sync_user_dates(self.course_id, self.user.id, assignments)
        # Nothing to write: ContentDates, UserDates and the savepoint
        with self.assertNumQueries(4):
            api.sync_user_dates(self.course_id, self.user.id, assignments)

    def test_deletes_duplicate_metadata_rows(self):
        """
        Test that duplicate metadata-only rows left by parallel syncs are deleted by the next sync.
        """
        with patch('edx_when.api._user_dates_by_content_date', return_value={}):
            for _ in range(2):
                api.sync_user_dates(self.course_id, self.user.id, [api.UserAssignment(self.homework)])
        homework_rows = models.UserDate.objects.filter(user=self.user, content_date=self.homework_due)
        first_id, _ = homework_rows.order_by('id').values_list('id', flat=True)

        result = api.sync_user_dates(self.course_id, self.user.id, [
            api.UserAssignment(self.homework, self.homework_component)
        ])

        # The course start, the course end and the homework had one duplicate each.
        assert result == (0, 1, 3)
        assert homework_rows.get().id == first_id
        assert homework_rows.get().first_component_block_id == self.homework_component

    def test_rolls_back_on_error(self):
        """
        Test that no row is created when a later write of the same sync fails.
        """
        with patch.object(models.UserDate.objects, 'bulk_update', side_effect=DatabaseError):
            with self.assertRaises(DatabaseError):
                api.sync_user_dates(self.course_id, self.user.id, [api.UserAssignment(self.homework)])

        assert not models.UserDate.objects.exists()


class TestUserAssignmentValidation(SimpleTestCase):
    """
    Tests for the UserAssignment dataclass __post_init__ validation.
    """

    def test_normalizes_first_component(self):
        block_key = make_block_id()
        first_component = make_block_id(block_type='problem')

        assert api.UserAssignment(block_key, str(first_component)).first_component_block_id == first_component
        assert api.UserAssignment(block_key, '').first_component_block_id is None

    def test_invalid_block_key_raises(self):
        with self.assertRaises(TypeError):
            api.UserAssignment('block-v1:testX+tt101+2019+type@sequential+block@1')
