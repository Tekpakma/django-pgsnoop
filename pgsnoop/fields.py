from dataclasses import dataclass

MAX_FIELD_BOOST = 10


@dataclass(frozen=True, slots=True)
class TextField:
    """A searched field: ``source`` is a model field or a ``__`` path through ``dependencies``.
    ``boost`` from 1 to 10 weights its full-text matches."""

    source: str
    boost: int = 1

    def __post_init__(self):
        if type(self.boost) is not int or not 1 <= self.boost <= MAX_FIELD_BOOST:
            raise ValueError(f"Field boost must be an integer from 1 to {MAX_FIELD_BOOST}.")

    @property
    def weight(self) -> str:
        if self.boost >= 8:
            return "A"
        if self.boost >= 5:
            return "B"
        if self.boost >= 3:
            return "C"
        return "D"


@dataclass(frozen=True, slots=True)
class KeywordField(TextField):
    """A scalar identifier with its own exact and prefix matching score."""


@dataclass(frozen=True, slots=True)
class StoredField:
    """A value returned with each result in ``metadata`` under the attribute's name, e.g. the
    name of a related object to show next to the title. It is not searched; a null value
    leaves the key out."""

    source: str
