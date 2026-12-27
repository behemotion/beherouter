"""A real beheaxi 0.3.1 model verb: flags for the simple fields, `--input-json` for all."""

from beheaxi import BeheaxiApp
from pydantic import BaseModel, Field

app = BeheaxiApp("modeltool", "0.1.0", "a model-verb tool")


class Inner(BaseModel):
    depth: int = 1


class RunInput(BaseModel):
    target: str = Field(description="Model to run.")
    steps: int = 10
    dry_run: bool = True
    tags: list[str] = []
    param: dict[str, float] = {}
    inner: Inner = Inner()


@app.command_from_model(RunInput, pinned=True)
def run(inp: RunInput) -> None:
    """Run the model."""
    app.emit(inp.model_dump(mode="json"))


if __name__ == "__main__":
    raise SystemExit(app.main())
