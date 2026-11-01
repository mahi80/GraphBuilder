import json
from importlib import resources

from ..model import Ontology


def list_seeds() -> list[str]:
    return sorted(p.name[:-5] for p in resources.files(__package__).iterdir() if p.name.endswith(".json"))


def load_seed(name: str) -> Ontology:
    if name not in list_seeds():
        raise KeyError(name)
    data = json.loads(resources.files(__package__).joinpath(f"{name}.json").read_text("utf-8"))
    return Ontology.model_validate(data)
