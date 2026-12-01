from __future__ import annotations

from dataclasses import dataclass, field
from typing import Callable, Literal, Optional

TypeFamily = Literal["int", "decimal", "string", "uuid", "date", "time", "bool", "other"]
Evidence = Literal["declared", "name", "inclusion", "ranked", "semantic", "agent"]
InclusionFn = Callable[[str, str, str, str, int], float]


@dataclass(frozen=True)
class Column:
    name: str
    type_family: TypeFamily
    nullable: bool = True
    comment: str = ""
    enum_values: tuple[str, ...] = ()
    is_pk: bool = False
    is_indexed: bool = False


@dataclass(frozen=True)
class ForeignKey:
    left_table: str
    left_columns: tuple[str, ...]
    right_table: str
    right_columns: tuple[str, ...]
    constraint_name: str = ""


@dataclass
class Table:
    name: str
    comment: str = ""
    columns: dict[str, Column] = field(default_factory=dict)
    primary_key: tuple[str, ...] = ()


@dataclass
class CatalogSnapshot:
    tables: dict[str, Table]
    declared_foreign_keys: list[ForeignKey] = field(default_factory=list)
    dialect: str = "mysql"


@dataclass(frozen=True)
class JoinEdge:
    left_table: str
    left_columns: tuple[str, ...]
    right_table: str
    right_columns: tuple[str, ...]
    evidence: Evidence
    inclusion: Optional[float] = None
    comment: Optional[str] = None

    def key(self) -> tuple[str, str, str, str]:
        return (
            self.left_table,
            self.left_columns[0],
            self.right_table,
            self.right_columns[0],
        )

    def predicate(self) -> str:
        left = self.left_columns[0]
        right = self.right_columns[0]
        return f"{self.left_table}.{left} = {self.right_table}.{right}"


@dataclass
class JoinGraph:
    edges: list[JoinEdge]
    adj: dict[str, list[JoinEdge]]
