"""Generator that the integration tests run on an Infrahub worker."""  # noqa: INP001

from typing import Any

from infrahub_sdk.generator import InfrahubGenerator


class TagFromWidget(InfrahubGenerator):
    """Create a tag with the name of the widget, or fail when the widget has no color."""

    async def generate(self, data: dict[str, Any]) -> None:
        """Run for one widget."""
        widget = data["TestingWidget"]["edges"][0]["node"]
        name = widget["name"]["value"]
        if widget["color"]["value"] is None:
            msg = f"{name} has no color"
            raise ValueError(msg)
        tag = await self.client.create(kind="BuiltinTag", data={"name": f"generated-{name}"})
        await tag.save(allow_upsert=True)
