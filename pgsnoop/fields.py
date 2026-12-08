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


class AccessKey:
    """Values stored with each document as access keys, so search can authorize with one
    indexed array comparison instead of the compiled policy, see `SearchIndex.access_keys()`.

    Each source is a model field or a ``__`` path through ``dependencies``, such as
    ``"stack__group_id"``. Every non-null value becomes the key ``"<namespace>:<value>"``;
    several sources add their keys to the same namespace. ``namespace`` defaults to the
    attribute name. Sources must be integer, UUID or character columns.
    """

    __slots__ = ("namespace", "sources")

    def __init__(self, *sources: str, namespace: str | None = None):
        if not sources or not all(type(source) is str and source for source in sources):
            raise ValueError("Declare at least one access key source.")
        if namespace is not None:
            _check_namespace(namespace)
        self.sources: tuple[str, ...] = sources
        self.namespace: str | None = namespace

    def __set_name__(self, owner, name):
        if self.namespace is None:
            _check_namespace(name)
            self.namespace = name

    def __repr__(self):
        return f"AccessKey({', '.join(map(repr, self.sources))}, namespace={self.namespace!r})"

    def key(self, value: object) -> str:
        """The key for a source value, for example ``group.key(12) == "group:12"``."""
        if self.namespace is None:
            raise ValueError("Declare the access key on a search index or give it a namespace.")
        return f"{self.namespace}:{value}"


def _check_namespace(namespace):
    if (
        type(namespace) is not str
        or not namespace
        or len(namespace) > 64
        or not all(
            character.isascii() and (character.isalnum() or character in "_-.")
            for character in namespace
        )
    ):
        raise ValueError(
            "Access key namespaces are 1 to 64 ASCII letters, digits, '_', '-' or '.'."
        )


@dataclass(frozen=True, slots=True)
class StoredField:
    """A value returned with each result in ``metadata`` under the attribute's name, e.g. the
    name of a related object to show next to the title. It is not searched; a null value
    leaves the key out."""

    source: str
