from dataclasses import dataclass


@dataclass
class Doc:
    source: str
    ref: str
    text: str
