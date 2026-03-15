from flask_sqlalchemy import SQLAlchemy
import json

db = SQLAlchemy()

DOMAINS = [
    "Data Verse",
    "Web Arc",
    "Competitive Programming",
    "Design",
    "Content",
    "Photography",
    "PR",
    "EB",
]

DAYS = ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday"]

TIME_SLOTS = [
    "08:00-08:50",
    "09:00-09:50",
    "10:00-10:50",
    "11:00-11:50",
    "12:00-12:50",
    "13:00-13:50",
    "14:00-14:50",
    "15:00-15:50",
    "16:00-16:50",
]


def default_timetable():
    """Returns a blank timetable dict (all Free)."""
    return {day: {slot: "Free" for slot in TIME_SLOTS} for day in DAYS}


class Member(db.Model):
    __tablename__ = "member"

    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(120), nullable=False)
    reg_no = db.Column(db.String(50), nullable=False, unique=True)
    email = db.Column(db.String(120), nullable=False)
    phone = db.Column(db.String(20), nullable=False)
    domain = db.Column(db.String(50), nullable=False)
    position = db.Column(db.String(80), nullable=False)
    timetable_drive_link = db.Column(db.String(500), nullable=True)
    _timetable_json = db.Column("timetable_json", db.Text, nullable=True)

    @property
    def timetable(self):
        if self._timetable_json:
            try:
                return json.loads(self._timetable_json)
            except Exception:
                pass
        return default_timetable()

    @timetable.setter
    def timetable(self, data):
        self._timetable_json = json.dumps(data)

    def to_dict(self):
        return {
            "id": self.id,
            "name": self.name,
            "reg_no": self.reg_no,
            "email": self.email,
            "phone": self.phone,
            "domain": self.domain,
            "position": self.position,
            "timetable_drive_link": self.timetable_drive_link,
        }
