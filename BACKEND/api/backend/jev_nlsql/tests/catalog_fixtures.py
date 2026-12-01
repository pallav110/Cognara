"""Inline catalog snapshots for join-compiler and adapter tests."""

from __future__ import annotations

from jev_nlsql.types import CatalogSnapshot, Column, ForeignKey, Table


def declared_fk_catalog() -> CatalogSnapshot:
    return CatalogSnapshot(
        dialect="mysql",
        tables={
            "departments": Table(
                name="departments",
                columns={
                    "id": Column(name="id", type_family="int", nullable=False, is_pk=True, ordinal=1),
                    "name": Column(name="name", type_family="string", nullable=False, ordinal=2),
                },
                primary_key=("id",),
            ),
            "employees": Table(
                name="employees",
                columns={
                    "id": Column(name="id", type_family="int", nullable=False, is_pk=True, ordinal=1),
                    "department_id": Column(
                        name="department_id",
                        type_family="int",
                        nullable=False,
                        ordinal=2,
                    ),
                },
                primary_key=("id",),
            ),
        },
        declared_foreign_keys=[
            ForeignKey(
                left_table="employees",
                left_columns=("department_id",),
                right_table="departments",
                right_columns=("id",),
                constraint_name="fk_employees_department",
            )
        ],
    )


def name_tier_catalog() -> CatalogSnapshot:
    return CatalogSnapshot(
        dialect="mysql",
        tables={
            "customers": Table(
                name="customers",
                columns={
                    "id": Column(name="id", type_family="int", nullable=False, is_pk=True, ordinal=1),
                    "name": Column(name="name", type_family="string", nullable=False, ordinal=2),
                },
                primary_key=("id",),
            ),
            "orders": Table(
                name="orders",
                columns={
                    "id": Column(name="id", type_family="int", nullable=False, is_pk=True, ordinal=1),
                    "customer_id": Column(
                        name="customer_id",
                        type_family="int",
                        nullable=False,
                        ordinal=2,
                    ),
                    "customerId": Column(
                        name="customerId",
                        type_family="int",
                        nullable=True,
                        ordinal=3,
                    ),
                },
                primary_key=("id",),
            ),
        },
    )
