from sqlalchemy import Column, DateTime, func, text
from sqlalchemy.dialects.postgresql import UUID


def uuid_pk():
    return Column(
        UUID(as_uuid=True), primary_key=True, server_default=text("gen_random_uuid()")
    )


class Timestamps:
    created_at = Column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    updated_at = Column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
