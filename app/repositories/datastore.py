"""
In-Memory Repository and Seed Data Store.
Provides thread-safe access to application entities following the Repository Pattern.
"""
import threading
from typing import List, Optional, Dict
from app.models.student import Student
from app.repositories.seed_students import generate_roster, DEFAULT_CLASS_SIZE
from app.models.feedback import Comment
from app.models.poll import Poll
from app.models.meeting_summary import MeetingSummary, ActionItem, TranscriptSnippet
from app.models.homework_review import HomeworkSubmission
from app.models.session import (
    ClassSession, CheckInAttempt,
    ARIEL_UNIVERSITY_NAME, ARIEL_UNIVERSITY_LAT, ARIEL_UNIVERSITY_LNG, DEFAULT_RADIUS_METERS
)


class DataStore:
    """
    Singleton / Central Repository managing data access and in-memory persistence.
    """
    _instance = None
    _lock = threading.Lock()

    def __new__(cls):
        with cls._lock:
            if cls._instance is None:
                cls._instance = super(DataStore, cls).__new__(cls)
                cls._instance._initialize()
            return cls._instance

    def _initialize(self):
        self._students: Dict[str, Student] = {}
        self._comments: List[Comment] = []
        self._polls: Dict[str, Poll] = {}
        self._active_poll_id: Optional[str] = None
        self._meeting_summary: Optional[MeetingSummary] = None
        self._submissions: Dict[str, HomeworkSubmission] = {}  # real uploads only – no seeded reviews
        self._session: Optional[ClassSession] = None
        # Concurrency: one re-entrant lock serialises every attendance write, so 100+ students
        # checking in at the same second can never corrupt the roster.
        self.lock = threading.RLock()
        # Increases on every roster change; lets the instructor's poll skip unchanged data.
        self.roster_version = 0
        self._seed_data()

    def bump_version(self) -> int:
        self.roster_version += 1
        return self.roster_version

    def _seed_data(self):
        # 0. Class session settings (Ariel University location, rotating QR) – closed until the lecturer starts it
        self._session = ClassSession(
            session_id="cs302_lec08",
            course_name="Introduction to Software Engineering (OOP, OOD)",
            instructor_name="",
            classroom_name=ARIEL_UNIVERSITY_NAME,
            classroom_lat=ARIEL_UNIVERSITY_LAT,
            classroom_lng=ARIEL_UNIVERSITY_LNG,
            allowed_radius_meters=DEFAULT_RADIUS_METERS,
            qr_mode="dynamic",
            qr_rotation_interval_seconds=20
        )
        # Not "live" until the lecturer presses Start Session – check-ins are closed before that.
        self._session.is_active = False

        # No pre-seeded check-in attempts: the audit log only shows real attempts.

        # 1. Seed Students (the real class list – see seed_students.py)
        for record in generate_roster(DEFAULT_CLASS_SIZE):
            self._students[record["student_id"]] = Student(
                avatar=f"https://api.dicebear.com/7.x/notionists/svg?seed={record['student_id']}",
                **record
            )

        # 2-4. Comments, polls and lecture summaries start EMPTY – only what students and the lecturer
        #      really write, vote or upload is shown. (No invented comments, votes or transcripts.)
        self._meeting_summary = None

        # 5. Homework reviews start empty: only real student uploads are reviewed (no invented examples).

    # Data Access Methods
    def get_all_students(self) -> List[Student]:
        return list(self._students.values())

    def add_student(self, student: Student) -> Student:
        self._students[student.student_id] = student
        return student

    def get_student(self, student_id: str) -> Optional[Student]:
        return self._students.get(student_id)

    def get_all_comments(self) -> List[Comment]:
        # Return sorted by upvotes descending, then timestamp descending
        return sorted(self._comments, key=lambda c: (c.upvotes, c.timestamp), reverse=True)

    def add_comment(self, comment: Comment) -> Comment:
        self._comments.insert(0, comment)
        return comment

    def get_comment(self, comment_id: str) -> Optional[Comment]:
        for c in self._comments:
            if c.id == comment_id:
                return c
        return None

    def get_active_poll(self) -> Optional[Poll]:
        if self._active_poll_id and self._active_poll_id in self._polls:
            return self._polls[self._active_poll_id]
        return None

    def get_all_polls(self) -> List[Poll]:
        return list(self._polls.values())

    def save_poll(self, poll: Poll) -> Poll:
        self._polls[poll.id] = poll
        self._active_poll_id = poll.id
        return poll

    def get_meeting_summary(self) -> Optional[MeetingSummary]:
        return self._meeting_summary

    def get_all_reviews(self) -> List[HomeworkSubmission]:
        return list(self._submissions.values())

    def get_review(self, submission_id: str) -> Optional[HomeworkSubmission]:
        return self._submissions.get(submission_id)

    def add_review(self, submission: HomeworkSubmission) -> HomeworkSubmission:
        with self.lock:
            self._submissions[submission.submission_id] = submission
        return submission

    def get_active_session(self) -> Optional[ClassSession]:
        return self._session

    def set_session(self, session: ClassSession) -> ClassSession:
        self._session = session
        return session
