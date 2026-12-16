from factory.base import Factory


class PydanticConstructFactory(Factory):
    """Builds Pydantic models via ``model_construct`` so factories can use field names directly even though the upstream models declare ``validation_alias``es."""

    class Meta:
        abstract = True

    @classmethod
    def _build(cls, model_class, *args, **kwargs):
        return model_class.model_construct(**kwargs)

    @classmethod
    def _create(cls, model_class, *args, **kwargs):
        return model_class.model_construct(**kwargs)
