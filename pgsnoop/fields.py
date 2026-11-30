from dataclasses import dataclass

MAX_FIELD_BOOST = 10


@dataclass(frozen=True, slots=True)
class TextField:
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
