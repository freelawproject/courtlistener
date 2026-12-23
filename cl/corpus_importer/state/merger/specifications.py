"""Specifications that declare how a merger merges each field of its model."""

from __future__ import annotations

import itertools
import logging
import operator
import typing
from abc import ABC, abstractmethod
from collections.abc import (
    Callable,
    Iterable,
    Mapping,
    Sequence,
)
from dataclasses import InitVar, dataclass, field
from enum import Enum, Flag, auto
from typing import (
    Any,
    Final,
    cast,
    overload,
    override,
)

from django.contrib.contenttypes.fields import GenericForeignKey
from django.core.exceptions import FieldDoesNotExist, ObjectDoesNotExist
from django.db.models import (
    Field,
    ForeignObjectRel,
    Model,
    OneToOneRel,
    Prefetch,
    QuerySet,
    prefetch_related_objects,
)
from django.db.models.query_utils import DeferredAttribute
from model_utils.tracker import DescriptorWrapper

from cl.corpus_importer.state.utils import MergeResult

from . import state as MergerState
from .parameters import (
    Create,
    RelatedParams,
    ThroughParameters,
    Update,
)

if typing.TYPE_CHECKING:
    from django.db.models.fields import _FieldDescriptor
    from django.db.models.fields.related_descriptors import RelatedManager

    from .base import Merger
    from .pool import Pool

logger = logging.getLogger(__name__)

type Transformer[Scrape, Params, Database: Model, Transformed] = Callable[
    [Scrape, Params, Database | None], Transformed
]


class Source(Flag):
    """The kinds of input an expression reads when it is evaluated."""

    NONE = 0
    MERGE = auto()
    DATABASE = auto()
    CONSTANT = auto()


@dataclass(slots=True, kw_only=True, eq=False)
class MergerSpecification[Scrape, Params, Database: Model, Transform]:
    """Base for a merger class attribute that declares how one model field is merged.

    Attributes:
        transform: Callable transforming a combination of the scrape, parameters, and DB values into the final value.
        field: The model field associated with this specification. Not set until after `run_validation` has run with no errors.
    """

    _name: str = ""
    transform: Transformer[Scrape, Params, Database, Transform] = field(
        init=False
    )
    field: Field = field(init=False, repr=False)
    _sources: Source = Source.NONE
    _annotations: tuple[str, ...] = ()
    _db_fields: tuple[str, ...] = ()

    def _depend_on(self, *sources: Any) -> None:
        """Record that this specification reads everything `sources` read.

        Args:
            *sources: The specifications this one depends on.
        """
        specs = [s for s in sources if isinstance(s, MergerSpecification)]
        for s in specs:
            self._sources |= s._sources
        self._annotations = tuple(
            dict.fromkeys(
                itertools.chain(
                    self._annotations, *(s._annotations for s in specs)
                )
            )
        )
        self._db_fields = tuple(
            dict.fromkeys(
                itertools.chain(
                    self._db_fields, *(s._db_fields for s in specs)
                )
            )
        )

    def run_validation(
        self, merger: type[Merger[Scrape, Params, Any]]
    ) -> list[Exception]:
        """Runs validation for this spec against the given merger, returning any errors found."""
        try:
            f = merger.config.model._meta.get_field(self._name)
        except FieldDoesNotExist as e:
            return [e]
        if isinstance(f, GenericForeignKey):
            return [
                TypeError(
                    f"{self._name}: Generic foreign keys are not supported yet."
                )
            ]
        errors = self.validate(f)
        if not errors:
            self.field = f
        return errors

    def validate(self, field: Field | ForeignObjectRel) -> list[Exception]:
        """Validate this specification for the given field.

        Args:
            field: The field to validate this specification for.

        Returns:
            A list of errors encountered during validation.
        """
        return []

    def __set_name__(self, owner: type, name: str) -> None:
        """Take the name of the merger attribute this specification is assigned to."""
        from .base import Merger

        if not issubclass(owner, Merger):
            return
        self._name = name

    def __get__(self, instance: object, owner: type | None = None) -> Any:
        """Compute the field's value for a merger that has no object to merge into yet.

        A merger stores the values it has computed on itself, so this is only
        reached for a specification that reads the database, before the
        merger's `update` has run. The value is the one the field has with
        nothing stored, and is kept on the merger.

        Raises:
            AttributeError: If the merge has ended without the value having been computed.
        """
        from .base import Merger

        if not isinstance(instance, Merger):
            return self
        if not isinstance(state := instance.state, MergerState.DerivedData):
            raise AttributeError(self._name)
        value = self.transform(state.scrape, state.params, None)
        vars(instance)[self._name] = value
        return value


@dataclass(slots=True, kw_only=True, eq=False)
class AttributeMerger[Scrape, Params, Database: Model, Transform](
    MergerSpecification[Scrape, Params, Database, Transform]
):
    """An expression computing one model attribute at merge time.

    Because attribute access is proxied, a name that isn't defined on the class becomes a deferred lookup that fails when the merge runs.
    """

    def __getattr__(self, name: str) -> _AttrProxy | Any:
        """Build an expression reading an attribute of this one's value.

        Names defined on the class resolve to the expression's own attribute
        instead, so a scraped attribute called e.g. `transform` cannot be
        reached this way.

        Args:
            name: The attribute to read at merge time.

        Returns:
            The expression for the attribute, or this expression's own attribute when `name` is defined on the class.
        """
        for cls in self.__class__.__mro__:
            if hasattr(cls, name):
                return getattr(cls, name).__get__(self)

        # ABCs and other stuff inspect dunder attributes to function
        if name.startswith("__"):
            raise AttributeError(name)

        return _AttrProxy(_previous=self, _key=name)

    def __getitem__(self, key: Any) -> _ItemProxy:
        """Build an expression indexing this one's value at merge time.

        Args:
            key: The key to look up. Can be a literal or an expression.

        Returns:
            The expression for the indexed value.
        """
        return _ItemProxy(_previous=self, _key=key)

    def __call__(self, *args: Any, **kwargs: Any) -> _CallProxy:
        """Build an expression calling this one's value at merge time.

        Arguments can be literals or expressions.

        Args:
            *args: Positional arguments for the call.
            **kwargs: Keyword arguments for the call.

        Returns:
            The expression for the call's result.
        """
        return _CallProxy(previous=self, args=args, kwargs=kwargs)

    # pyrefly: ignore[bad-override]
    def __eq__(self, other: object) -> Comparison:
        """Build a comparison of this expression with another one.

        Args:
            other: The expression to compare with.

        Returns:
            The comparison of this expression (left) with `other` (right), or
            `NotImplemented` when `other` is not an expression.
        """
        if not isinstance(other, AttributeMerger):
            return NotImplemented
        return VerboseComparison(self, other)

    # Defining `__eq__` removes the inherited hash; expressions are hashed and
    # compared by identity wherever they are collected.
    __hash__ = object.__hash__


class Comparison(ABC):
    """Base class for comparisons between expressions.

    Attributes:
        stored: The stored database attribute side of the comparison.
        field: The stored field, set when `stored` is a bare `Database`. The scraped value is converted by it before it is compared.
    """

    __slots__ = ("stored", "field")

    field: Field | None

    def __init__(self, stored: AttributeMerger):
        """Shared initialization for comparisons."""
        self.stored: Final[AttributeMerger] = stored

    @abstractmethod
    def bind(self, merger: type[Merger]) -> list[Exception]:
        """Bind this comparison to the given merger and verify that the binding is valid.

        Returns:
            Any validation errors.
        """

    @classmethod
    def ensure(
        cls, v: str | bool | VerboseComparison
    ) -> VerboseComparison | ShorthandComparison:
        """Ensures that a term is an acceptable `Comparison` subclass.

        Args:
            v: The term to check

        Returns:
            `VerboseComparison` if the input is a `VerboseComparison` or `ShorthandComparison` if the input is a `str`.

        Raises:
            TypeError: If the input is an invalid type.
        """
        match v:
            case str():
                return ShorthandComparison(v)
            case VerboseComparison():
                return v
            case _:
                raise TypeError(
                    f"{type(v)} cannot be a comparison. Valid types are str and VerboseComparison (== between two AttributeMergers)."
                )

    def stored_value(self, row: Model) -> Any:
        """Evaluate the stored side on a row.

        Args:
            row: A stored row, loaded with the pool's annotations if the term reads any.

        Returns:
            The row's value for the term.
        """
        return self.stored.transform(None, None, row)

    @abstractmethod
    def scraped_raw(self, state: MergerState.Lookup[Any, Any, Any]) -> Any:
        """Evaluate the scraped side for a merger, before the stored field converts it.

        Args:
            merger: The merger being matched; the shorthand reads the value it computed for its attribute.
            state: The merger's state, whose scrape and params an explicit term is evaluated against.

        Returns:
            The scraped value as the merger has it.
        """

    def scraped_value(self, state: MergerState.Lookup[Any, Any, Any]) -> Any:
        """Evaluate the scraped side for a merger.

        Args:
            merger: The merger being matched; the shorthand reads the value it computed for its attribute.
            state: The merger's state, whose scrape and params an explicit term is evaluated against.

        Returns:
            The value to compare with `stored_value`, converted by the stored field when there is one.

        Raises:
            django.core.exceptions.ValidationError: If the stored field rejects the scraped value.
        """
        value = self.scraped_raw(state)
        if self.field is None:
            return value
        return self.field.to_python(value)


class VerboseComparison(Comparison):
    """A term declaring that two expressions must evaluate to equal values.

    Attributes:
        scraped: The expression for the scraped value.
    """

    __slots__ = ("scraped",)

    def __init__(self, left: AttributeMerger, right: AttributeMerger):
        """Initialize an expression requiring that `left == right` after evaluation.

        Raises:
            ValueError: If both `left` and `right` are sourced from the database or neither is. Or if the the database side of the comparison reads scraped data.
        """
        if left._sources & Source.DATABASE == right._sources & Source.DATABASE:
            raise ValueError(
                "Exactly one side of a term must read the stored row (Database or Annotation)"
            )
        if left._sources & Source.DATABASE:
            stored = left
            scraped = right
        else:
            stored = right
            scraped = left

        super().__init__(stored)
        self.scraped: Final[AttributeMerger] = scraped
        self.field = (
            stored._field if isinstance(stored, _DatabaseProxy) else None
        )

    @override
    def bind(self, merger: type[Merger]) -> list[Exception]:
        if self.stored._sources & Source.MERGE:
            return [
                ValueError(
                    "The stored side of a term may only read Database, Annotation and Constant"
                )
            ]
        return []

    @override
    def scraped_raw(self, state: MergerState.Lookup[Any, Any, Any]) -> Any:
        return self.scraped.transform(state.scrape, state.params, None)

    def __repr__(self) -> str:
        return f"VerboseComparison({self.stored!r} == {self.scraped!r})"


class ShorthandComparison(Comparison):
    """A term declaring that a scraped value must be equal to a stored database value.

    Attributes:
        attribute: The name of the scraped attribute on the merger.
    """

    __slots__ = ("attribute",)

    def __init__(self, term: str):
        """Initialize an expression requiring that `Merger.<term> == Model.<field>` when evaluated.

        Parameters:
            term: The name of the scraped attribute on the merger.
        """
        self.attribute: Final[str] = term

    @override
    def bind(self, merger: type[Merger]) -> list[Exception]:
        field = next(
            (
                f
                for f in merger.config.model._meta.concrete_fields
                if self.attribute == f.name or self.attribute == f.attname
            ),
            None,
        )

        if field is None:
            return [
                ValueError(
                    f"{self.attribute!r} is not a concrete field of {merger.config.model.__name__}"
                )
            ]

        if self.attribute not in merger.config.registry.attr:
            return [
                ValueError(
                    f"{merger.__name__} does not compute {self.attribute!r}."
                )
            ]

        super().__init__(_DatabaseProxy(attribute=field))
        self.field = field

        return []

    @override
    def scraped_raw(self, state: MergerState.Lookup[Any, Any, Any]) -> Any:
        return state.transformed[self.attribute]

    def __repr__(self) -> str:
        return f"ShorthandComparison({self.stored!r} == {self.attribute})"


@dataclass(slots=True, kw_only=True, eq=False)
class _AncestorProxy[M: Model](AttributeMerger):
    """Expression evaluating to the nearest ancestor of a given model type."""

    model: InitVar[type[M]]
    _sources: Source = field(default=Source.MERGE, init=False)

    def __post_init__(self, model: type[M]):
        """Create an expression looking up an ancestor.

        Args:
            model: The model class of the ancestor to look up.
        """

        def _ancestor(scrape: Any, params: Any, database: M | None) -> M:
            """Find the nearest parent of a given type among nested `RelatedParams`.

            Args:
                model: The model class of the parent to find.
                scrape: Unused.
                params: The params of the merger being run.
                database: The existing model instance from the database, if any.

            Returns:
                The nearest parent that is an instance of `model`.

            Raises:
                TypeError: If no parent of that type is in the chain
            """
            current = params
            while isinstance(current, RelatedParams):
                if isinstance(current.parent, model):
                    return current.parent
                current = current.params
            raise TypeError(
                f"Unable to find model {model.__name__} in ancestor list"
            )

        self.transform = _ancestor


@dataclass(slots=True, kw_only=True, eq=False)
class _ConstantProxy(AttributeMerger):
    """Expression evaluating to a fixed value."""

    _value: Any
    _sources: Source = field(default=Source.CONSTANT, init=False)
    transform: Transformer = field(init=False)

    def __post_init__(self):
        v = self._value
        self.transform = lambda s, p, m: v


@dataclass(slots=True, kw_only=True, eq=False)
class _ScrapeProxy(AttributeMerger):
    """Expression evaluating to the scrape itself."""

    _sources: Source = field(default=Source.MERGE, init=False)
    transform: Transformer = field(default=lambda s, p, m: s, init=False)


@dataclass(slots=True, kw_only=True, eq=False)
class _ParamsProxy(AttributeMerger):
    """Expression evaluating to the merger's params."""

    _sources: Source = field(default=Source.MERGE, init=False)
    transform: Transformer = field(default=lambda s, p, m: p, init=False)


@dataclass(slots=True, kw_only=True, eq=False)
class _DatabaseProxy(AttributeMerger):
    """Expression evaluation to the DB row matched by a merger."""

    _field: Field = field(init=False)
    attribute: InitVar[DeferredAttribute | DescriptorWrapper | Field]

    def __post_init__(
        self, attribute: DeferredAttribute | DescriptorWrapper | Field
    ):
        """Create an expression evaluating to a field of the matched DB row.

        Args:
            attribute: The field to read, as accessed from the model class.
        """
        if not isinstance(attribute, Field):
            field = attribute.field
        else:
            field = attribute
        # Read the column itself, so a foreign key yields its ID rather than
        # fetching the related row.
        getter = operator.attrgetter(field.attname)
        self._field: Field = field
        self.transform = lambda s, p, m: getter(m) if m is not None else None
        self._sources = Source.DATABASE
        self._db_fields = (*self._db_fields, field.name)

    @override
    def validate(self, field: Field | ForeignObjectRel) -> list[Exception]:
        """Check that the field merged into is concrete and on a model that has the field read."""
        errors = super().validate(field)

        if not field.concrete:
            errors.append(
                TypeError(
                    f"Field {field.name} must be concrete to be used in merger specifications."
                )
            )

        if not issubclass(field.model, self._field.model):
            errors.append(
                TypeError(
                    f"Field {self._field.name} is from {self._field.model.__name__} and cannot be merged into {field.model.__name__}.{field.name}"
                )
            )

        return errors

    def __repr__(self) -> str:
        return f"{self._field.model.__name__}.{self._field.name}"


@dataclass(slots=True, kw_only=True, eq=False)
class _AnnotationProxy(AttributeMerger):
    """Expression evaluating to a value a pool annotated onto the matched row."""

    key: InitVar[str]
    _sources: Source = field(default=Source.DATABASE, init=False)

    def __post_init__(self, key: str):
        """Create an expression reading a pool annotation.

        Args:
            key: The keyword the annotation was given in the pool's `annotate`.
        """
        # An annotation is not a column, so it adds nothing to `_db_fields`,
        # which feeds the columns a pool loads.
        self._annotations = (key,)
        getter = operator.attrgetter(key)
        self.transform = lambda s, p, m: getter(m)


@dataclass(slots=True, kw_only=True, eq=False)
class _AttrProxy(AttributeMerger):
    """Expression reading an attribute of another expression's value."""

    _key: str
    _previous: AttributeMerger

    def __post_init__(self):
        self._depend_on(self._previous)
        if isinstance(self._previous, _AttrProxy):
            self._key = f"{self._previous._key}.{self._key}"
            self._previous = self._previous._previous
        getter = operator.attrgetter(self._key)
        match self._previous:
            case _ScrapeProxy():
                self.transform = lambda s, p, m: getter(s)
            case _ParamsProxy():
                self.transform = lambda s, p, m: getter(p)
            case _ConstantProxy():
                v = self._previous._value
                self.transform = lambda s, p, m: getter(v)
            case _:
                g = self._previous.transform
                self.transform = lambda s, p, m: getter(g(s, p, m))


@dataclass(slots=True, kw_only=True, eq=False)
class _ItemProxy(AttributeMerger):
    """Expression indexing another expression's value."""

    _key: str
    _previous: AttributeMerger | Any
    transform: Transformer = field(init=False)

    def __post_init__(self):
        """Create an expression indexing a value."""
        self._depend_on(self._previous, self._key)
        if isinstance(self._key, AttributeMerger):
            f = self._key.transform
            match self._previous:
                case _ScrapeProxy():
                    self.transform = lambda s, p, m: s[f(s, p, m)]
                case _ParamsProxy():
                    self.transform = lambda s, p, m: p[f(s, p, m)]
                case _ConstantProxy():
                    v = self._previous._value
                    self.transform = lambda s, p, m: v[f(s, p, m)]
                case _:
                    g = self._previous.transform
                    self.transform = lambda s, p, m: g(s, p, m)[f(s, p, m)]
        else:
            getter = operator.itemgetter(self._key)
            match self._previous:
                case _ScrapeProxy():
                    self.transform = lambda s, p, m: getter(s)
                case _ParamsProxy():
                    self.transform = lambda s, p, m: getter(p)
                case _ConstantProxy():
                    v = self._previous._value
                    self.transform = lambda s, p, m: getter(v)
                case _:
                    g = self._previous.transform
                    self.transform = lambda s, p, m: getter(g(s, p, m))


@dataclass(slots=True, kw_only=True, eq=False)
class _CallProxy(AttributeMerger):
    """Expression calling another expression's value."""

    previous: InitVar[AttributeMerger]
    args: InitVar[tuple[AttributeMerger | Any, ...]]
    kwargs: InitVar[Mapping[str, AttributeMerger | Any]]

    def __post_init__(
        self,
        previous: AttributeMerger,
        args: tuple[AttributeMerger | Any, ...],
        kwargs: Mapping[str, AttributeMerger | Any],
    ):
        """Create an expression calling a value.

        Arguments can be literals or expressions.

        Args:
            previous: The expression whose value is called.
            args: Positional arguments for the call.
            kwargs: Keyword arguments for the call.
        """

        # Three cheers for unintuitive behavior! (late binding)
        def _make_transform(
            v: AttributeMerger | Any,
        ) -> Transformer[Any, Any, Any, Any]:
            """Wrap an argument so expressions and plain values evaluate alike.

            Args:
                v: The argument to wrap.

            Returns:
                A transform evaluating to the argument's value.
            """
            if isinstance(v, AttributeMerger):
                return v.transform
            return lambda s, p, m: v

        arg_fns = tuple(_make_transform(arg) for arg in args)
        kwarg_fns = tuple(
            (k, _make_transform(kwarg)) for k, kwarg in kwargs.items()
        )

        self._depend_on(previous, *args, *kwargs.values())

        match previous:
            case _ConstantProxy():
                f = previous._value
                self.transform = lambda s, p, m: f(
                    *(a(s, p, m) for a in arg_fns),
                    **{k: v(s, p, m) for k, v in kwarg_fns},
                )
            case _:
                f = previous.transform
                self.transform = lambda s, p, m: f(s, p, m)(
                    *(a(s, p, m) for a in arg_fns),
                    **{k: v(s, p, m) for k, v in kwarg_fns},
                )


@dataclass(slots=True, kw_only=True, eq=False)
class _CoalesceProxy(AttributeMerger):
    """Expression evaluating to the first usable value among several expressions."""

    args: InitVar[tuple[AttributeMerger]]
    default: InitVar[Any]

    def __post_init__(
        self, args: tuple[AttributeMerger], default: Any
    ) -> None:
        """Create an expression choosing between values.

        Args:
            args: The expressions to choose between, in order of preference. Those after the first one yielding a truthy value or an integer are not evaluated.
            default: The value to evaluate to when no expression yields a usable one. It is used as-is, even if it is an expression.
        """
        self._depend_on(*args)
        self.transform = lambda s, p, m: next(
            (
                v
                for arg in args
                if bool((v := arg.transform(s, p, m))) or isinstance(v, int)
            ),
            default,
        )


def Fn[F: Callable](f: F) -> F:
    """Wrap a callable so it can be invoked at merge time, e.g. `Fn(parse_date)(Scrape(dict)["filed"])`.

    Args:
        f: The callable to invoke at merge time.

    Returns:
        An expression typed as `F` so calls to it type-check.
    """
    # pyrefly: ignore[bad-return]
    return _ConstantProxy(_value=f)


def Scrape[T](_: type[T]) -> T:
    """Start an expression from the scrape passed to the merger, e.g. `Scrape(dict)["docket_number"]`.

    Args:
        _: The type of the scrape. Never instantiated or checked at runtime.

    Returns:
        An expression typed as `T` so chained accesses type-check.
    """
    # pyrefly: ignore[bad-return]
    return _ScrapeProxy()


def Params[T](_: type[T]) -> T:
    """Start an expression from the params passed to the merger, e.g. `Params(DocketParams).court_id`.

    Args:
        _: The type of the params. Never instantiated or checked at runtime.

    Returns:
        An expression typed as `T` so chained accesses type-check.
    """
    # pyrefly: ignore[bad-return]
    return _ParamsProxy()


# TODO: The `| GT` is required by Pyrefly's odd handling of `_id` fields compared to others
def Database[ST, GT](field: _FieldDescriptor[Field[ST, GT]] | GT) -> GT | None:
    """Start an expression from a model field passed to the merger, e.g. `Database(Docket.docket_number)`.

    Args:
        field: The model field accessed from the model class.

    Returns:
        An expression typed as the type of the model field so chained accesses type-check.
    """
    # pyrefly: ignore[bad-return,bad-argument-type]
    return _DatabaseProxy(attribute=field)


def Annotation(key: str) -> Any:
    """Start an expression from a value a pool annotated onto each row.

    Args:
        key: The keyword the annotation was given in the pool's `annotate`.

    Returns:
        An expression typed `Any`.
    """
    return _AnnotationProxy(key=key)


def Ancestor[M: Model](model: type[M]) -> M:
    """Start an expression from a parent this merger is nested under, e.g. `Ancestor(Docket).court`.

    Only usable in mergers run as a relation of another merger; evaluation raises `TypeError` if no parent of type `model` exists.

    Args:
        model: The model class of the parent to use. The nearest parent of that type is chosen.

    Returns:
        An expression typed as `M` so chained accesses type-check.
    """
    # pyrefly: ignore[bad-return]
    return _AncestorProxy(model=model)


def Constant[T](value: T) -> T:
    """Build an expression that always evaluates to the same value.

    Args:
        value: The value to evaluate to. The same object is shared by every merge, so it should not be mutable state.

    Returns:
        An expression typed as `T`.
    """
    # pyrefly: ignore[bad-return]
    return _ConstantProxy(_value=value)


@overload
def Coalesce[T](*args: T | None, default: T) -> T: ...
@overload
def Coalesce[T](*args: T, default: None = ...) -> T: ...
def Coalesce[T](*args: T | None, default: T | None = None) -> T | None:
    """Output the first truthy, boolean, or integer argument, with a default.

    Args:
        *args: The values to coalesce
        default: The value to output if all arguments are non-integer, non-boolean falsy values. Specifications passed to this parameter will not be evaluated

    Returns:
        An expression typed `T | None`.
    """
    args = tuple(
        arg if isinstance(arg, AttributeMerger) else Constant(arg)
        for arg in args
    )
    # pyrefly:ignore[bad-return,bad-argument-type]
    return _CoalesceProxy(args=args, default=default)


@dataclass(slots=True)
class RelatedMerger[
    Scrape,
    Params,
    Transform,
    Child,
    RM: Model,
](
    MergerSpecification[Scrape, Params, Any, Transform],
    ABC,
):
    """Base specification for merging a related object with its own merger."""

    merger: type[Merger[Child, RelatedParams[Params], RM]]
    attribute: InitVar[AttributeMerger[Scrape, Params, Any, Transform]]
    after: Iterable[str] = field(default=(), kw_only=True)

    def __post_init__(
        self,
        attribute: AttributeMerger[Scrape, Params, Any, Transform],
    ):
        """Declare a relation merged by another merger.

        Args:
            merger: The merger for the related objects.
            attribute: The expression computing the related scrape data.
            after: The names of the sibling relations that must be merged before this one.
        """
        super().__init__()
        self._depend_on(attribute)
        self.transform = attribute.transform
        self.after: frozenset[str] = frozenset(self.after)

    def validate(self, field: Field | ForeignObjectRel) -> list[Exception]:
        """Check that the field is a relation to the related merger's model."""
        errors = super().validate(field)
        if not field.related_model:
            errors.append(
                TypeError(f"Field {self._name} is not a related field")
            )
        if (
            field.related_model is not None
            and field.related_model != self.merger.config.model
        ):
            if field.related_model == "self":
                errors.append(
                    TypeError(
                        f"{self._name}: Merging self references is not supported yet."
                    )
                )
            else:
                errors.append(
                    TypeError(
                        f"Field {self._name} is related to {field.related_model.__name__}, not {self.merger.config.model.__name__}"
                        # type: ignore[union-attr]
                    )
                )
        if self.merger.pool is None:
            errors += [
                ValueError(
                    f"{self._name}: {self.merger.__name__} cannot be matched in "
                    f"{type(self.pool).__name__}: {error}"
                )
                for error in self.merger.match.check_pool(self.pool)
            ]
        return errors

    @property
    def _default_pool(self) -> Pool:
        """The pool the related merger is matched in when it declares none: what the parent holds in the relation."""
        from .pool import Siblings

        return Siblings()

    @property
    def pool(self) -> Pool:
        """The pool the related merger's rows are matched in: the one it declares, or the default for this kind of relation."""
        return self.merger.pool or self._default_pool

    @property
    def prefetch(self) -> list[Prefetch]:
        """The `prefetch_related` lookups, relative to the parent's model, loading everything that merging this relation looks for.

        A relation is only prefetched when its merger is matched among what the
        parent holds in it. Any other pool reads rows the relation does not
        hold.
        """
        from .pool import Siblings

        if not isinstance(pool := self.pool, Siblings):
            return []
        return [
            Prefetch(
                self._name,
                pool.query(
                    self.merger,
                    cast(
                        QuerySet[RM],
                        self.merger.config.model._default_manager.all(),
                    ),
                    self.merger.match.tiers[0].ordering,
                ),
            )
        ]

    @abstractmethod
    def merge(
        self, parent: RM | None, merger_input: Transform, params: Params
    ) -> MergeResult:
        """Merge the related objects for ``parent``.

        Args:
            parent: The object the related objects belong to, if it exists yet.
            merger_input: The value `transform` computed for this relation in the parent's merge.
            params: The params of the parent's merger.
        """
        ...


@dataclass(slots=True)
class OneToOneMerger[Scrape, Params, Child, RM: Model](
    RelatedMerger[
        Scrape,
        Params,
        Child | None,
        Child,
        RM,
    ]
):
    """Class encapsulating logic for merging a one-to-one relationship, in either direction."""

    forward: bool = field(default=True, init=False)
    parent_name: str | None = field(default=None, init=False)

    def validate(self, field: Field | ForeignObjectRel) -> list[Exception]:
        """Validate the field and, along the way, learn which side of the relation it is."""
        errors = super().validate(field)
        if not field.one_to_one:
            errors.append(
                TypeError(f"{self._name}: Is not a one-to-one field")
            )
            return errors
        if isinstance(field, OneToOneRel):
            self.forward = False
            self.parent_name = field.field.name
        return errors

    def merge(
        self, parent: RM | None, merger_input: Child | None, params: Params
    ) -> MergeResult:
        """Run the merge method on the appropriate inputs for the given relationship."""
        if merger_input is None:
            return MergeResult.unnecessary()

        if parent is None:
            if not self.forward:
                # A reverse relation is merged after its parent exists, so
                # there is nothing to hang the child off of without one.
                logger.error("%s: No parent model specified", self._name)
                return MergeResult.failed(self.merger.config.model.__name__)
            db_obj = None
        else:
            # Reading the relation off the parent would load the whole
            # object; this is skipped for one that is already loaded.
            prefetch_related_objects(
                [parent],
                Prefetch(
                    self._name,
                    self.merger.config.model._default_manager.only(
                        *self.merger.config.fields
                    ),
                ),
            )
            try:
                db_obj = cast(RM | None, getattr(parent, self._name))
            except ObjectDoesNotExist:
                # Unlike a forward one-to-one, an absent reverse relation
                # raises instead of returning None.
                db_obj = None

        return self.merger(
            merger_input,
            existing=Create() if db_obj is None else Update(db_obj),
            params=RelatedParams(
                params, parent=parent, parent_name=self.parent_name
            ),
        ).merge()


def OneToOneRelation[Scrape, Params, Child, RM: Model](
    merger: type[Merger[Child, RelatedParams[Params], RM]],
    attribute: Child | None,
    *,
    after: Iterable[str] = (),
) -> Any:
    """Declare a one-to-one relation.

    An attribute that yields ``None`` skips the relation.
    """
    if not isinstance(attribute, AttributeMerger):
        raise TypeError("The value of `attribute` must be an attribute merger")
    return OneToOneMerger(merger, attribute, after=after)


class ManyStrategy(Enum):
    """Enum specifying how to handle already-present values when merging n-to-many relationships."""

    APPEND = "append"
    """Leave set of existing values and add new values"""
    REPLACE = "replace"
    """Replace entire set of existing values with new values"""
    DISASSOCIATE = "disassociate"
    """Remove associations to values absent from the new data but keep the objects themselves in the DB"""


@dataclass(slots=True)
class NToManyMerger[Scrape, Params, Child, RM: Model](
    RelatedMerger[Scrape, Params, Sequence[Child], Child, RM],
    ABC,
):
    """Class encapsulating logic for merging an N-to-many relationship."""

    strategy: ManyStrategy = field(default=ManyStrategy.REPLACE, kw_only=True)

    def _children_result_and_manager(
        self, parent: RM, transformed: Sequence[Child]
    ) -> tuple[Sequence[Child], MergeResult, RelatedManager[Any]]:
        """Get the children to merge, the result so far, and the parent's manager for the relation."""
        related_manager: RelatedManager[Any] = getattr(parent, self._name)
        if isinstance(transformed, (str, bytes)):
            return (
                [],
                MergeResult.failed(self.merger.config.model.__name__),
                related_manager,
            )
        return transformed, MergeResult.unnecessary(), related_manager

    def merge(
        self,
        parent: RM | None,
        merger_input: Sequence[Child],
        params: Params,
    ) -> MergeResult:
        """Run the merge method on the appropriate inputs for the given relationship."""
        from .match import MatchGroup

        if parent is None:
            logger.error("Parent not provided for N to many merging")
            return MergeResult.failed(self.merger.config.model.__name__)

        transformed, result, related_manager = (
            self._children_result_and_manager(parent, merger_input)
        )

        if not transformed:
            return result

        related_params = RelatedParams(params, parent=parent)

        children = MatchGroup(
            self.merger,
            self.pool,
            relation=related_manager.all(),
            params=related_params,
        )
        child_mergers = [
            self.merger(
                child,
                params=related_params,
                manager=related_manager,
                group=children,
            )
            for child in transformed
        ]
        related_objects: list[RM] = []
        for child_merger in child_mergers:
            result |= child_merger.merge()
            if isinstance(state := child_merger.state, MergerState.Complete):
                related_objects.append(state.output)

        match self.strategy:
            case ManyStrategy.REPLACE:
                if len(related_objects) == len(child_mergers):
                    children.reader.prune(
                        related_manager.all(), {r.pk for r in related_objects}
                    )
            case ManyStrategy.DISASSOCIATE:
                related_manager.set(related_objects)
            # If we're using the `APPEND` strategy, we don't need to do anything special since the `RelatedManager`
            # handles everything for us
            case _:
                pass

        return result


class OneToManyMerger[Scrape, Params, Child, RM: Model](
    NToManyMerger[Scrape, Params, Child, RM]
):
    """Class encapsulating logic for merging a one-to-many relationship.

    More precisely: defines how to merge a collection of `B` models which have
    foreign keys pointing to a single `A` model (i.e. `DocketEntry` ->
    `Docket`).
    """

    def validate(self, field: Field | ForeignObjectRel) -> list[Exception]:
        """Check that the field is a one-to-many relation to the merger's model."""
        errors = super().validate(field)
        if not field.one_to_many:
            errors.append(
                TypeError(f"{self._name}: Is not a one-to-many field")
            )
        return errors


def OneToManyRelation[Scrape, Params, Child, RM: Model](
    merger: type[Merger[Child, RelatedParams[Params], RM]],
    attribute: Sequence[Child],
    *,
    strategy: ManyStrategy = ManyStrategy.REPLACE,
    after: Iterable[str] = (),
) -> Any:
    """Declare a one-to-many relation merged with ``merger``."""
    if not isinstance(attribute, AttributeMerger):
        raise TypeError("The value of `attribute` must be an attribute merger")
    return OneToManyMerger(merger, attribute, strategy=strategy, after=after)


@dataclass(slots=True)
class ManyToManyMerger[
    Scrape,
    Params,
    Transform,
    ThruM: Model,
    RM: Model,
](NToManyMerger[Scrape, Params, Transform, RM]):
    """Class encapsulating logic for merging a many-to-many relationship.

    A scrape whose transform yields no children is treated as a partial scrape: existing related objects and through rows are left untouched.
    """

    through: (
        type[Merger[Transform, ThroughParameters[Params], ThruM]] | None
    ) = None
    through_strategy: ManyStrategy = field(
        default=ManyStrategy.REPLACE, kw_only=True
    )

    def validate(self, field: Field | ForeignObjectRel) -> list[Exception]:
        """Check that the field is a many-to-many relation.

        With a through merger, also check that the field's through and related models match the mergers' models.
        """
        errors = super().validate(field)
        if not field.many_to_many:
            errors.append(
                TypeError(f"{self._name}: Is not a many-to-many field")
            )

        if self.through:
            if field.remote_field.through != self.through.config.model:  # type: ignore[union-attr]
                errors.append(
                    TypeError(
                        f"{self._name}: Model for through merger is {self.through.config.model.__name__} not {field.remote_field.through.__name__}"  # type: ignore[union-attr]
                    )
                )

            if field.remote_field.model != self.merger.config.model:  # type: ignore[union-attr]
                errors.append(
                    TypeError(
                        f"{self._name}: Model for source merger is {self.merger.config.model.__name__} not {field.remote_field.model.__name__}"  # type: ignore[union-attr]
                    )
                )

            if self.merger.pool is None:
                errors += [
                    ValueError(
                        f"{self._name}: {self.through.__name__} cannot be matched in "
                        f"{type(self.through_pool).__name__}: {error}"
                    )
                    for error in self.through.match.check_pool(
                        self.through_pool
                    )
                ]

        return errors

    @property
    @override
    def _default_pool(self) -> Pool:
        """The pool the related merger is matched in when it declares none.

        With a through merger the related objects are not tied to the parent
        by the relation alone, so they are matched among every object of their
        model; without one they are what the parent holds in the relation.
        """
        from .pool import Global

        if self.through is None:
            return super()._default_pool
        return Global()

    @property
    def through_pool(self) -> Pool:
        """The pool the through merger's rows are matched in: the one it declares, or what the parent holds in the through model."""
        from .pool import Siblings

        declared = None if self.through is None else self.through.pool
        return declared or Siblings()

    def merge(
        self,
        parent: RM | None,
        merger_input: Sequence[Transform],
        params: Params,
    ) -> MergeResult:
        """Run the merge method on the appropriate inputs for the given relationship."""
        from .match import MatchGroup

        if parent is None:
            logger.error("%s: No parent model specified", self._name)
            return MergeResult.failed(self.merger.config.model.__name__)
        if self.through is None:
            # If there's no `through` model, everything is functionally the same as `OneToMany`
            return super().merge(parent, merger_input, params)

        transformed, result, related_manager = (
            self._children_result_and_manager(parent, merger_input)
        )

        if not transformed:
            return result

        related_params = RelatedParams(params, parent=parent)

        # We don't pass the manager, because it will automatically create `through` objects, which we don't want in
        # this case
        children = MatchGroup(
            self.merger,
            self.pool,
            relation=related_manager.all(),
            params=related_params,
        )
        child_mergers = [
            self.merger(child, params=related_params, group=children)
            for child in transformed
        ]
        merged_children: list[tuple[Transform, RM]] = []
        children_to_keep: set[Any] = set()
        for child_merger in child_mergers:
            result |= child_merger.merge()
            match child_merger.state:
                case MergerState.Complete(state=state, output=output):
                    merged_children.append((state.scrape, output))
                    children_to_keep.add(output.pk)
                case MergerState.Failed(
                    state=MergerState.Update(instance=existing)
                ):
                    children_to_keep.add(existing.pk)
                case _:
                    pass

        # A failed merge can leave behind a row that its merger never identified:
        # invalid input and an ambiguous lookup both give up without finding the
        # existing row. Those rows aren't in the keep set, so a `REPLACE` prune has to be
        # skipped entirely rather than deleting data a later scrape could still match.
        all_children_merged = len(merged_children) == len(child_mergers)
        if self.strategy is ManyStrategy.REPLACE and all_children_merged:
            # Delete everything we didn't update or create along with associated objects
            children.reader.prune(related_manager.all(), children_to_keep)

        # Only through objects belonging to this parent are matched or
        # pruned; other parents' relationships are out of scope for this
        # merge.
        through_relation = cast(
            QuerySet[ThruM],
            self.through.config.model._default_manager.filter(
                **{related_manager.source_field_name: parent}  # type: ignore[attr-defined]
            ),
        )
        throughs = MatchGroup(
            self.through,
            self.through_pool,
            relation=through_relation,
            params=related_params,
        )
        through_mergers = [
            self.through(
                child_scrape,
                params=ThroughParameters(
                    params,
                    parent=parent,
                    source=parent,
                    source_name=related_manager.source_field_name,  # type: ignore[attr-defined]
                    target=child,
                    target_name=related_manager.target_field_name,  # type: ignore[attr-defined]
                ),
                group=throughs,
            )
            for child_scrape, child in merged_children
        ]
        through_objects: list[ThruM] = []
        for through_merger in through_mergers:
            result |= through_merger.merge()
            if isinstance(state := through_merger.state, MergerState.Complete):
                through_objects.append(state.output)

        # Through mergers exist only for children that merged successfully, so
        # a failed child's through row is never in the keep set. Pruning is
        # only safe when every child produced output.
        if (
            self.through_strategy is ManyStrategy.REPLACE
            and all_children_merged
            and len(through_objects) == len(through_mergers)
        ):
            throughs.reader.prune(
                through_relation, {t.pk for t in through_objects}
            )

        return result


def ManyToManyRelation[Scrape, Params, Child, ThruM: Model, RM: Model](
    merger: type[Merger[Child, RelatedParams[Params], RM]],
    attribute: Sequence[Child],
    through: type[Merger[Child, ThroughParameters[Params], ThruM]]
    | None = None,
    *,
    strategy: ManyStrategy = ManyStrategy.REPLACE,
    through_strategy: ManyStrategy = ManyStrategy.REPLACE,
    after: Iterable[str] = (),
) -> Any:
    """Declare a many-to-many relation merged with ``merger`` and, optionally, ``through``."""
    if not isinstance(attribute, AttributeMerger):
        raise TypeError("The value of `attribute` must be an attribute merger")
    return ManyToManyMerger(
        merger,
        attribute,
        through,
        strategy=strategy,
        through_strategy=through_strategy,
        after=after,
    )
