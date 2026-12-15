"""Paste this into a Fabric PySpark notebook; call copy_delta_tables with the pack config."""

import re
from uuid import UUID


def build_plan(config):
    if config.get("synthetic") is not False:
        raise ValueError("Synthetic or unverified migration packs cannot run.")

    def guid(key):
        value = UUID(config[key])
        if not value.int:
            raise ValueError(f"{key} must not be empty.")
        return str(value)

    source_ws, source_item = guid("sourceWorkspaceId"), guid("sourceLakehouseId")
    target_ws, target_item = guid("destinationWorkspaceId"), guid("destinationLakehouseId")
    if source_ws == target_ws or source_item == target_item:
        raise ValueError("Use a different destination workspace and Lakehouse.")
    tables = config["tables"]
    if not isinstance(tables, list) or not tables:
        raise ValueError("List the approved physical Delta tables (table or schema.table).")
    if any(not isinstance(name, str) or not re.fullmatch(
        r"[A-Za-z_][A-Za-z_0-9]*(?:\.[A-Za-z_][A-Za-z_0-9]*)?", name
    ) for name in tables):
        raise ValueError("Use simple table or schema.table names only.")
    if len({name.lower() for name in tables}) != len(tables):
        raise ValueError("Duplicate table names are not allowed.")

    def path(ws, item, name):
        return f"abfss://{ws}@onelake.dfs.fabric.microsoft.com/{item}/Tables/{name.replace('.', '/')}"

    return [(name, path(source_ws, source_item, name), path(target_ws, target_item, name))
            for name in tables]


def copy_delta_tables(spark, config, *, apply=False, bindings_reviewed=False):
    plan = build_plan(config)
    if apply is not True:
        return [{"table": name, "source": src, "destination": dst, "status": "Preview"}
                for name, src, dst in plan]
    if bindings_reviewed is not True:
        raise ValueError("Confirm physical source tables and an approved, empty destination.")

    def exists(path):
        target = spark._jvm.org.apache.hadoop.fs.Path(path)
        return target.getFileSystem(spark._jsc.hadoopConfiguration()).exists(target)

    def load(path, version=None):
        reader = spark.read.format("delta")
        return (reader if version is None else reader.option("versionAsOf", version)).load(path)

    snapshots = []
    for name, src, dst in plan:
        if exists(dst):
            raise FileExistsError(f"Destination already exists: {dst}. Nothing has been copied.")
        if not exists(dst.rsplit("/", 1)[0]):
            raise ValueError(f"Create the destination Tables root/schema first for {name}.")
        version = spark.sql(f"DESCRIBE HISTORY delta.`{src}` LIMIT 1").first()["version"]
        details = spark.sql(f"DESCRIBE DETAIL delta.`{src}`").first()
        snapshots.append((name, src, dst, version, details["partitionColumns"]))

    results = []
    for name, src, dst, version, partitions in snapshots:
        try:
            source = load(src, version)
            source_count = source.count()
            writer = source.write.format("delta").mode("errorifexists")
            if partitions:
                writer = writer.partitionBy(*partitions)
            writer.save(dst)
            target = load(dst)
            target_count = target.count()
            if target_count != source_count or target.schema.simpleString() != source.schema.simpleString():
                raise ValueError(f"Column name/type or row-count mismatch ({source_count} vs {target_count}).")
            result = {"table": name, "sourceVersion": version, "rows": target_count,
                      "destination": dst, "status": "Schema and row count matched"}
            results.append(result)
            print(result)
        except Exception as error:
            raise RuntimeError(f"Stopped at {name}. Inspect {dst} before retrying; completed "
                               "tables and any partial destination were retained.") from error
    return results
