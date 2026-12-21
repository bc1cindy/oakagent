"""The visibility of data: a repository's code, a corpus, the files a session holds."""

import enum


class Visibility(enum.Enum):
    """Whether data may reach a public place. `|` combines two, and any private part makes the
    whole private."""

    PUBLIC = "public"
    PRIVATE = "private"

    @classmethod
    def of(cls, flag: object) -> "Visibility":
        """Returns the visibility a GitHub or stored flag means. No other code turns a flag into
        one."""
        return cls.PRIVATE if flag else cls.PUBLIC

    def __or__(self, other: "Visibility") -> "Visibility":
        return Visibility.PRIVATE if Visibility.PRIVATE in (self, other) else Visibility.PUBLIC
