from enum import StrEnum


class ProfileState(StrEnum):
    QUALIFIED = "Qualified"
    READY_TO_CONNECT = "Ready to Connect"
    READY_TO_MESSAGE = "Ready to Message"
    PENDING = "Pending"
    CONNECTED = "Connected"
    COMPLETED = "Completed"
    FAILED = "Failed"
