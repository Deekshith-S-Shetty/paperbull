from datetime import date, time

from sqlalchemy import Date, String, Time
from sqlalchemy.orm import Mapped, mapped_column

from paperbull.platform.db import Base


class CalendarRow(Base):
    __tablename__ = "market_calendar"

    day: Mapped[date] = mapped_column(Date, primary_key=True)
    is_trading: Mapped[bool]
    open_time: Mapped[time | None] = mapped_column(Time, nullable=True)
    close_time: Mapped[time | None] = mapped_column(Time, nullable=True)
    session_note: Mapped[str] = mapped_column(String, default="", server_default="")
