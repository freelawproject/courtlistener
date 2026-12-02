"""Specifications that declare how a merger merges each field of its model."""

from __future__ import annotations

import functools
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
from enum import Enum, Flag, auto
from typing import (
    Any,
    Final,
    cast,
    final,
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
    """The kinds of input an expression reads when it is evaluated.

    Flags combine with `|`, so an expression built from several inputs reports
    all of them. An expression reading nothing at all is `Source.NONE`.
    """

    NONE = 0
    MERGE = auto()
    DATABASE = auto()
    CONSTANT = auto()


class MergerSpecification[Scrape, Params, Output](ABC):
    """Base for a merger class attribute that declares how one model field is merged.

    Assigning a specification on a ``Merger`` subclass registers it under
    the attribute's name, which must be a field of the merger's model.
    """

    __slots__ = ("_name", "_sources", "_annotations", "_db_fields")

    def __init__(self, /) -> None:
        """Build a specification; its name is set when it is assigned on a merger."""
        self._name: str = ""
        self._sources: Source = Source.NONE
        self._annotations: tuple[str, ...] = ()
        self._db_fields: tuple[str, ...] = ()

    def _depend_on(self, *sources: Any) -> None:
        """Record that this specification reads everything `sources` read.

        Args:
            *sources: The values this specification is built from. Only
                those that are specifications contribute anything.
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
        return self.validate(f)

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
            AttributeError: If the merge has ended without the value having
                been computed.
        """
        from .base import Merger

        if not isinstance(instance, Merger):
            return self
        if not isinstance(state := instance.state, MergerState.DerivedData):
            raise AttributeError(self._name)
        value = self.transform(state.scrape, state.params, None)
        vars(instance)[self._name] = value
        return value

    @abstractmethod
    def transform[M: Model](
        self, scrape: Scrape, params: Params, database: M | None
    ) -> Output:
        """Get the field's value from the scrape, params, and existing DB model if any."""
        ...


class AttributeMerger[Scrape, Params, Transform](
    MergerSpecification[Scrape, Params, Transform]
):
    """An expression computing one model attribute at merge time.

    Instances are not built directly: start from `Scrape`, `Params`,
    `Ancestor`, `Constant` or `Fn` and proxy attribute access, indexing and
    calls. Nothing is evaluated until `transform` is called.

    Because attribute access is proxied, a name that isn't defined on the class
    becomes a deferred lookup that fails when the merge runs.
    """

    __slots__ = ("_transform",)

    _transform: Transformer[Any, Any, Any, Any]

    def __getattr__(self, name: str) -> _AttrProxy | Any:
        """Build an expression reading an attribute of this one's value.

        Names defined on the class resolve to the expression's own attribute
        instead, so a scraped attribute called e.g. `transform` cannot be
        reached this way.

        Args:
            name: The attribute to read at merge time.

        Returns:
            The expression for the attribute, or this expression's own
            attribute when `name` is defined on the class.
        """
        for cls in self.__class__.__mro__:
            if hasattr(cls, name):
                return getattr(cls, name).__get__(self)

        # ABCs and other stuff inspect dunder attributes to function
        if name.startswith("__"):
            raise AttributeError(name)

        return _AttrProxy(self, name)

    def __getitem__(self, key: Any) -> _ItemProxy:
        """Build an expression indexing this one's value at merge time.

        Args:
            key: The index or key to look up. An expression is evaluated
                against the same scrape and params first; anything else is
                used as-is.

        Returns:
            The expression for the indexed value.
        """
        return _ItemProxy(self, key)

    def __call__(self, *args: Any, **kwargs: Any) -> _CallProxy:
        """Build an expression calling this one's value at merge time.

        Arguments that are expressions are evaluated against the same scrape
        and params first; all others are passed through as-is.

        Args:
            *args: Positional arguments for the call.
            **kwargs: Keyword arguments for the call.

        Returns:
            The expression for the call's result.
        """
        return _CallProxy(self, args, kwargs)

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

    @override
    @final
    def transform[M: Model](
        self, scrape: Scrape, params: Params, database: M | None
    ) -> Transform:
        """Evaluate this expression.

        Args:
            scrape: The scrape being merged.
            params: The params passed to the merger.
            database: The existing model instance from the database, if any.

        Returns:
            The value of the expression for this scrape and params.
        """
        return self._transform(scrape, params, database)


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

        super().__init__(_DatabaseProxy(field))
        self.field = field

        return []

    @override
    def scraped_raw(self, state: MergerState.Lookup[Any, Any, Any]) -> Any:
        return state.transformed[self.attribute]

    def __repr__(self) -> str:
        return f"ShorthandComparison({self.stored!r} == {self.attribute})"


class _AncestorProxy[M: Model](AttributeMerger):
    """Expression evaluating to the nearest ancestor of a given model type."""

    def __init__(self, model: type[M]):
        """Create an expression looking up an ancestor.

        Args:
            model: The model class of the ancestor to look up.
        """
        super().__init__()
        self._sources = Source.MERGE
        self._transform = functools.partial(_ancestor, model)


def _ancestor[M: Model](
    model: type[M], scrape: Any, params: Any, database: M | None
) -> M:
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
    raise TypeError(f"Unable to find model {model.__name__} in ancestor list")


class _ConstantProxy(AttributeMerger):
    """Expression evaluating to a fixed value."""

    __slots__ = ("_value",)

    def __init__(self, value: Any):
        """Create an expression evaluating to a fixed value.

        Args:
            value: The value to evaluate to. It is shared between every
                merge, so it should not be mutated.
        """
        super().__init__()
        self._sources = Source.CONSTANT
        self._transform = lambda s, p, m: value
        self._value = value


class _ScrapeProxy(AttributeMerger):
    """Expression evaluating to the scrape itself."""

    def __init__(self):
        """Create an expression evaluating to the scrape."""
        super().__init__()
        self._sources = Source.MERGE
        self._transform = lambda s, p, m: s


class _ParamsProxy(AttributeMerger):
    """Expression evaluating to the merger's params."""

    def __init__(self):
        """Create an expression evaluating to the params."""
        super().__init__()
        self._sources = Source.MERGE
        self._transform = lambda s, p, m: p


class _DatabaseProxy(AttributeMerger):
    """Expression evaluation to the DB row matched by a merger."""

    __slots__ = ("_field",)

    def __init__(
        self, attribute: DeferredAttribute | DescriptorWrapper | Field
    ) -> None:
        """Create an expression evaluating to a field of the matched DB row.

        Args:
            attribute: The field to read, as accessed from the model class.
        """
        super().__init__()
        if not isinstance(attribute, Field):
            field = attribute.field
        else:
            field = attribute
        # Read the column itself, so a foreign key yields its ID rather than
        # fetching the related row.
        getter = operator.attrgetter(field.attname)
        self._field: Field = field
        self._sources = Source.DATABASE
        self._transform = lambda s, p, m: getter(m) if m is not None else None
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


class _AnnotationProxy(AttributeMerger):
    """Expression evaluating to a value a pool annotated onto the matched row."""

    __slots__ = ()

    def __init__(self, key: str) -> None:
        """Create an expression reading a pool annotation.

        Args:
            key: The keyword the annotation was given in the pool's `annotate`.
        """
        super().__init__()
        # An annotation is not a column, so it adds nothing to `_db_fields`,
        # which feeds the columns a pool loads.
        self._sources = Source.DATABASE
        self._annotations = (key,)
        getter = operator.attrgetter(key)
        self._transform = lambda s, p, m: getter(m)


class _AttrProxy(AttributeMerger):
    """Expression reading an attribute of another expression's value."""

    __slots__ = ("_key", "_previous")

    def __init__(self, previous: AttributeMerger, key: str):
        """Create an expression reading an attribute.

        Args:
            previous: The expression whose value the attribute is read from.
            key: The name of the attribute to read.
        """
        super().__init__()
        self._depend_on(previous)
        if isinstance(previous, _AttrProxy):
            key = f"{previous._key}.{key}"
            previous = previous._previous
        self._key = key
        self._previous: AttributeMerger = previous
        getter = operator.attrgetter(key)
        match previous:
            case _ScrapeProxy():
                self._transform = lambda s, p, m: getter(s)
            case _ParamsProxy():
                self._transform = lambda s, p, m: getter(p)
            case _ConstantProxy():
                v = previous._value
                self._transform = lambda s, p, m: getter(v)
            case _:
                g = previous._transform
                self._transform = lambda s, p, m: getter(g(s, p, m))


class _ItemProxy(AttributeMerger):
    """Expression indexing another expression's value."""

    __slots__ = ()

    def __init__(self, previous: AttributeMerger, key: AttributeMerger | Any):
        """Create an expression indexing a value.

        Args:
            previous: The expression whose value is indexed.
            key: The index or key to look up. An expression is evaluated at
                merge time; anything else is used as-is.
        """
        super().__init__()
        self._depend_on(previous, key)
        if isinstance(key, AttributeMerger):
            f = key._transform
            match previous:
                case _ScrapeProxy():
                    self._transform = lambda s, p, m: s[f(s, p, m)]
                case _ParamsProxy():
                    self._transform = lambda s, p, m: p[f(s, p, m)]
                case _ConstantProxy():
                    v = previous._value
                    self._transform = lambda s, p, m: v[f(s, p, m)]
                case _:
                    g = previous._transform
                    self._transform = lambda s, p, m: g(s, p, m)[f(s, p, m)]
        else:
            getter = operator.itemgetter(key)
            match previous:
                case _ScrapeProxy():
                    self._transform = lambda s, p, m: getter(s)
                case _ParamsProxy():
                    self._transform = lambda s, p, m: getter(p)
                case _ConstantProxy():
                    v = previous._value
                    self._transform = lambda s, p, m: getter(v)
                case _:
                    g = previous._transform
                    self._transform = lambda s, p, m: getter(g(s, p, m))


class _CallProxy(AttributeMerger):
    """Expression calling another expression's value."""

    __slots__ = ()

    def __init__(
        self,
        previous: AttributeMerger,
        args: tuple[AttributeMerger | Any, ...],
        kwargs: Mapping[str, AttributeMerger | Any],
    ):
        """Create an expression calling a value.

        Arguments that are expressions are evaluated at merge time; anything
        else is passed through as-is.

        Args:
            previous: The expression whose value is called.
            args: Positional arguments for the call.
            kwargs: Keyword arguments for the call.
        """
        super().__init__()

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
                return v._transform
            return lambda s, p, m: v

        arg_fns = tuple(_make_transform(arg) for arg in args)
        kwarg_fns = {k: _make_transform(kwarg) for k, kwarg in kwargs.items()}

        self._depend_on(previous, *args, *kwargs.values())

        match previous:
            case _ConstantProxy():
                f = previous._value
                self._transform = lambda s, p, m: f(
                    *(a(s, p, m) for a in arg_fns),
                    **{k: v(s, p, m) for k, v in kwarg_fns.items()},
                )
            case _:
                f = previous._transform
                self._transform = lambda s, p, m: f(s, p, m)(
                    *(a(s, p, m) for a in arg_fns),
                    **{k: v(s, p, m) for k, v in kwarg_fns.items()},
                )


class _CoalesceProxy(AttributeMerger):
    """Expression evaluating to the first usable value among several expressions."""

    __slots__ = ()

    def __init__(self, *args: AttributeMerger, default: Any) -> None:
        """Create an expression choosing between values.

        Args:
            *args: The expressions to choose between, in order of
                preference. Those after the first one yielding a truthy
                value or an integer are not evaluated.
            default: The value to evaluate to when no expression yields a
                usable one. It is used as-is, even if it is an expression.
        """
        super().__init__()

        self._depend_on(*args)
        self._transform = lambda s, p, m: next(
            (
                v
                for arg in args
                if bool((v := arg._transform(s, p, m))) or isinstance(v, int)
            ),
            default,
        )


def Fn[F: Callable](f: F) -> F:
    """Wrap a callable so it can be invoked at merge time.

    Calling the result inside a merger definition builds an expression which
    invokes `f` when the merge runs, e.g. `Fn(parse_date)(Scrape(dict)["filed"])`.

    Args:
        f: The callable to invoke at merge time.

    Returns:
        An expression typed as `F` so calls to it type-check. It is not `f`:
        calling it returns another expression rather than `f`'s result, so it
        is only meaningful as (part of) a merger attribute.
    """
    # pyrefly: ignore[bad-return]
    return _ConstantProxy(f)


def Scrape[T](_: type[T]) -> T:
    """Start an expression from the scrape passed to the merger.

    For example, `Scrape(dict)["docket_number"]`.

    Args:
        _: The type of the scrape. Never instantiated or checked at runtime.

    Returns:
        An expression typed as `T` so chained accesses type-check. It is not
        a `T`: it has no value until the merge runs, so it is only meaningful
        as (part of) a merger attribute.
    """
    # pyrefly: ignore[bad-return]
    return _ScrapeProxy()


def Params[T](_: type[T]) -> T:
    """Start an expression from the params passed to the merger.

    For example, `Params(DocketParams).court_id`.

    Args:
        _: The type of the params. Never instantiated or checked at runtime.

    Returns:
        An expression typed as `T` so chained accesses type-check. It is not
        a `T`: it has no value until the merge runs, so it is only meaningful
        as (part of) a merger attribute.
    """
    # pyrefly: ignore[bad-return]
    return _ParamsProxy()


# TODO: The `| GT` is required by Pyrefly's odd handling of `_id` fields compared to others
def Database[ST, GT](field: _FieldDescriptor[Field[ST, GT]] | GT) -> GT | None:
    """Start an expression from a model field passed to the merger.

    For example, `Database(Docket.docket_number)`.

    Args:
        field: The model field accessed from the model class.

    Returns:
        An expression typed as the type of the model field so chained accesses type-check. It
        is not that type: it has no value until the merge runs, so it is only meaningful
        as (part of) a merger attribute.
    """
    # pyrefly: ignore[bad-return,bad-argument-type]
    return _DatabaseProxy(field)


def Annotation(key: str) -> Any:
    """Start an expression from a value a pool annotated onto each row.

    For example, `Annotation("role")` reads what `annotate(role=...)` put on
    the row. The annotation is not a column, so nothing is loaded for it.

    Args:
        key: The keyword the annotation was given in the pool's `annotate`.

    Returns:
        An expression typed `Any`, since the annotation's type is the pool's
        to know. It has no value until the merge runs, so it is only
        meaningful as (part of) a merger term.
    """
    return _AnnotationProxy(key)


def Ancestor[M: Model](model: type[M]) -> M:
    """Start an expression from a parent this merger is nested under.

    For example, `Ancestor(Docket).court`. Only usable in mergers run as a
    relation of another merger; evaluation raises `TypeError` if no parent of
    type `model` exists.

    Args:
        model: The model class of the parent to use. The nearest parent of
            that type is chosen.

    Returns:
        An expression typed as `M` so chained accesses type-check. It is not
        a model instance: it has no value until the merge runs, so it is only
        meaningful as (part of) a merger attribute.
    """
    # pyrefly: ignore[bad-return]
    return _AncestorProxy(model)


def Constant[T](value: T) -> T:
    """Build an expression that always evaluates to the same value.

    Args:
        value: The value to evaluate to. The same object is shared by every
            merge, so it should not be mutable state.

    Returns:
        An expression typed as `T`. It is not `value` itself, so it is only
        meaningful as (part of) a merger attribute.
    """
    # pyrefly: ignore[bad-return]
    return _ConstantProxy(value)


@overload
def Coalesce[T](*args: T | None, default: T) -> T: ...
@overload
def Coalesce[T](*args: T, default: None = ...) -> T: ...
def Coalesce[T](*args: T | None, default: T | None = None) -> T | None:
    """Output the first truthy, boolean, or integer argument, with a default.

    Args:
        *args: The values to coalesce
        default: The value to output if all arguments are non-integer, non-boolean falsy
            values. Will be treated as a literal value; specifications passed to this
            parameter will not be evaluated

    Returns:
        An expression typed `T | None`. It is not that expression, this is only
        to help the type checker enforce valid merger specifications
    """
    # pyrefly:ignore[bad-return,bad-argument-type]
    return _CoalesceProxy(*args, default=default)


class RelatedMerger[
    Scrape,
    Params,
    Transform,
    Child,
    RM: Model,
](
    MergerSpecification[Scrape, Params, Transform],
    ABC,
):
    """Base specification for merging a related object with its own merger."""

    __slots__ = "merger", "attribute", "after"

    def __init__(
        self,
        merger: type[Merger[Child, RelatedParams[Params], RM]],
        attribute: AttributeMerger[Scrape, Params, Transform],
        *,
        after: Iterable[str] = (),
    ):
        """Declare a relation merged by another merger.

        Args:
            merger: The merger for the related objects.
            attribute: The expression computing the related scrape data.
            after: The names of the sibling relations that must be merged
                before this one.
        """
        super().__init__()
        self.merger: type[Merger[Child, RelatedParams[Params], RM]] = merger
        self.attribute: AttributeMerger[Scrape, Params, Transform] = attribute
        self._depend_on(attribute)
        self.after: frozenset[str] = frozenset(after)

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
        if not (pool := self.pool).prefetchable:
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
            parent: The object the related objects belong to, if it exists
                yet.
            merger_input: The value `transform` computed for this relation
                in the parent's merge.
            params: The params of the parent's merger.
        """
        ...

    @override
    def transform[M: Model](
        self, scrape: Scrape, params: Params, database: M | None
    ) -> Transform:
        """Get the scrape data for the related objects."""
        return self.attribute.transform(scrape, params, database)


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

    __slots__: tuple[str, ...] = "forward", "parent_name"

    def __init__(
        self,
        merger: type[Merger[Child, RelatedParams[Params], RM]],
        attribute: AttributeMerger[Scrape, Params, Child | None],
        *,
        after: Iterable[str] = (),
    ):
        """Build the specification, assuming a forward relation until validated."""
        super().__init__(merger, attribute, after=after)
        self.forward: bool = True
        self.parent_name: str | None = None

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
    """Declare a one-to-one relation merged with ``merger``.

    Typed as ``Any`` so it can be assigned to a class attribute annotated
    with the related model. An attribute that yields ``None`` skips the
    relation.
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


class NToManyMerger[Scrape, Params, Child, RM: Model](
    RelatedMerger[Scrape, Params, Sequence[Child], Child, RM],
    ABC,
):
    """Class encapsulating logic for merging an N-to-many relationship."""

    __slots__: tuple[str, ...] = ("strategy",)

    def __init__(
        self,
        merger: type[Merger[Child, RelatedParams[Params], RM]],
        attribute: AttributeMerger[Scrape, Params, Sequence[Child]],
        *,
        strategy: ManyStrategy = ManyStrategy.REPLACE,
        after: Iterable[str] = (),
    ):
        """Build the specification with how to treat existing related objects."""
        super().__init__(merger, attribute, after=after)
        self.strategy: ManyStrategy = strategy

    def _children_result_and_manager(
        self, parent: RM, transformed: Sequence[Child]
    ) -> tuple[Sequence[Child], MergeResult, RelatedManager[Any]]:
        """Get the children to merge, the result so far, and the parent's manager for the relation.

        A string is a sequence, but never one of children: it yields no
        children and a failed result.
        """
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
    """Declare a one-to-many relation merged with ``merger``.

    Typed as ``Any`` so it can be assigned to a class attribute annotated
    with the related objects' type.
    """
    if not isinstance(attribute, AttributeMerger):
        raise TypeError("The value of `attribute` must be an attribute merger")
    return OneToManyMerger(merger, attribute, strategy=strategy, after=after)


class ManyToManyMerger[
    Scrape,
    Params,
    Transform,
    ThruM: Model,
    RM: Model,
](NToManyMerger[Scrape, Params, Transform, RM]):
    """Class encapsulating logic for merging a many-to-many relationship.

    A scrape whose transform yields no children is treated as a partial
    scrape: existing related objects and through rows are left untouched.
    """

    __slots__: tuple[str, ...] = (
        "through",
        "through_strategy",
    )

    def __init__(
        self,
        merger: type[Merger[Transform, RelatedParams[Params], RM]],
        attribute: AttributeMerger[Scrape, Params, Sequence[Transform]],
        through: type[Merger[Transform, ThroughParameters[Params], ThruM]]
        | None = None,
        *,
        strategy: ManyStrategy = ManyStrategy.REPLACE,
        through_strategy: ManyStrategy = ManyStrategy.REPLACE,
        after: Iterable[str] = (),
    ):
        """Build the specification with an optional merger for the through rows.

        Args:
            merger: Merges the related objects.
            attribute: Gets the related objects' inputs from the parent's
                scrape and params.
            through: Merges the through rows linking the parent to each
                related object.
            strategy: How to treat existing related objects.
            through_strategy: How to treat existing through rows.
            after: The names of the sibling relations that must be merged
                before this one.
        """
        super().__init__(merger, attribute, strategy=strategy, after=after)
        self.through: (
            type[Merger[Transform, ThroughParameters[Params], ThruM]] | None
        ) = through
        self.through_strategy: ManyStrategy = through_strategy

    def validate(self, field: Field | ForeignObjectRel) -> list[Exception]:
        """Check that the field is a many-to-many relation.

        With a through merger, also check that the field's through and
        related models match the mergers' models.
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
    """Declare a many-to-many relation merged with ``merger`` and, optionally, ``through``.

    Typed as ``Any`` so it can be assigned to a class attribute annotated
    with the related objects' type.
    """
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
