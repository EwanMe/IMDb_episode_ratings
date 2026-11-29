import csv
import gzip
import imdb.models
import logging
import os
import pandas as pd
import signal
import subprocess
import sys
import time
import urllib.request

from django.core.management.base import BaseCommand, CommandError, CommandParser
from django.db.models import Model
from imdb.datasets import dataset_details
from imdb.models import Title, Episode, Rating, Person, Role
from typing import Any

logger = logging.getLogger(__file__)


class Command(BaseCommand):
    """Management command for populating database with data from tsv files"""

    def add_arguments(self, parser: CommandParser) -> None:
        parser.add_argument(
            "tables",
            nargs="+",
            type=str,
            choices=[table.lower() for table in dataset_details.keys()],
        )

    def handle(self, *args: Any, **options: Any) -> str | None:
        signal.signal(signal.SIGINT, lambda signal, frame: sys.exit(0))
        for table in options["tables"]:
            self.populate_database(table)

    def prune_datasets(self, model: Model, df: pd.DataFrame) -> pd.DataFrame:
        """
        prunes superfluous rows from dataframe

        Args:
            model:  database model related to the dataframe
            df:     dataframe to prune

        Returns:
            pruned dataframe
        """

        if model == Title:
            df = df.drop(
                df[
                    ~df["titleType"].isin(["tvSeries", "tvEpisode", "short"])
                ].index
            )
        if model == Episode:
            tconsts = list(Title.objects.values_list("tconst", flat=True))

            df = df.drop(
                df[
                    ~df["parentTconst"].isin(tconsts)
                    | ~df["tconst"].isin(tconsts)
                ].index
            )

            # Remove titles with no related episodes
            # Mainly targeting standalone titles of type "short",
            # which are not part of a tv series.
            # for t in tconsts:
            #     query = Title.objects.filter(tconst=t)
            #     if not query.select_related("episode"):
            #         query.delete()
        elif model == Rating:
            tconsts = list(Title.objects.values_list("tconst", flat=True))
            df = df.drop(df[~df["tconst"].isin(tconsts)].index)
        elif model == Role:
            tconsts = list(Title.objects.values_list("tconst", flat=True))
            nconsts = list(Person.objects.values_list("nconst", flat=True))

            df = df.drop(
                df[
                    ~df["tconst"].isin(tconsts)
                    | ~df["nconst"].isin(nconsts)
                    | ~df["category"].isin(
                        ["director", "writer", "actor", "actress", "self"]
                    )
                ].index
            )

            df.insert(loc=0, column="id", value=None)

            # Remove Persons unrelated to any TV series title
            # nconsts = list(Role.objects.values_list("nconst", flat=True))
            # df = df.drop(df[~df["nconst"].isin(nconsts)].index)

            # nconsts = df["nconst"].tolist()
            # c = Person.objects.exclude(nconst__in=nconsts).count()
            # print("rows: ", c)

        return df

    def store_dataframe(
        self, df: pd.DataFrame, model: Model, details: dict[str, Any]
    ) -> None:
        """
        insert dataframe rows into database

        Args:
            df:       dataframe to insert
            model:    database model to populate
            details:  dataset meta data
        """

        df = df.replace({"\\N": None})
        df = self.prune_datasets(model, df)

        def eval_type(val, constructor):
            """
            applies the constructor to val if it's defined
            """
            return None if val is None else constructor(val)

        entries = list(
            map(
                lambda cols: model(
                    *[
                        eval_type(cols[i], constructor)
                        for i, constructor in enumerate(
                            details["cols"].values()
                        )
                    ]
                ),
                df.values.tolist(),
            )
        )

        logger.info("Storing rows in database...")
        # TODO: Use CSV file and SQL LOAD
        model.objects.bulk_create(
            entries, batch_size=600, ignore_conflicts=True
        )

    def get_dataset(self, details: dict[str, Any]) -> str:
        """
        downloads file from url specified in details and stores the tsv in a
        temporary file

        Args:
            details:  map of dataset meta data

        Returns:
            path to temp file
        """

        tmp_file = os.path.join(
            "/tmp", "imdb_datasets", details["url"].split("/")[-1]
        )

        timeout = 7 * 24 * 60 * 60  # 1 week
        if (
            not os.path.exists(tmp_file)
            or time.time() - os.path.getmtime(tmp_file) > timeout
        ):
            logger.info("Downloading file %s", details["url"])
            urllib.request.urlretrieve(details["url"], tmp_file)

        return tmp_file

    def get_memory_limit(self) -> float:
        """
        Retrieves memory limit of system in gibibytes

        Raises:
            OSError: if cgroup version couldn't be determined

        Returns:
            available memory in GiB
        """

        output = (
            subprocess.check_output(["stat", "-fc", "%T", "/sys/fs/cgroup/"])
            .decode("utf-8")
            .strip()
        )

        if output == "tmpfs":
            path = "/sys/fs/cgroup/memory/memory.limit_in_bytes"
        elif output == "cgroup2fs":
            path = "/sys/fs/cgroup/memory.max"
        else:
            raise OSError("Could not determine cgroup version")

        avail_mem = int(
            subprocess.check_output(["cat", path]).decode("utf-8")
        ) / (1024**3)
        return avail_mem

    def populate_table(self, model: Model, details: dict[str, Any]) -> None:
        """
        download tsv dataset, convert to dataframe, and insert into database

        Args:
            model:    database model to populate
            details:  dataset meta data
        """

        tmp_file = self.get_dataset(details)

        with gzip.open(tmp_file, "r") as tsv_file:
            # No need to compensate for zero-indexing since first row is header
            total_rows = 0
            for total_rows, _ in enumerate(tsv_file):
                pass
            tsv_file.seek(0)

            logger.info("Converting file %s to dataframe...", tmp_file)
            chunksize = 10**6
            chunks = pd.read_csv(
                tsv_file,
                delimiter="\t",
                quoting=csv.QUOTE_NONE,
                dtype=str if not details["converters"] else None,
                chunksize=chunksize,
                converters=details["converters"],
                usecols=(
                    details["cols"].keys()
                    if model != Role
                    else list(details["cols"].keys())[1:]
                ),
            )

            df = pd.DataFrame()
            mem_limit = self.get_memory_limit()

            # Load tsv chunkwise into dataframe to manage memory usage
            for i, chunk in enumerate(chunks):
                df = pd.concat([df, pd.DataFrame(chunk)], ignore_index=True)

                df_mem = df.memory_usage(deep=True).sum() / 1024**3
                logger.info("Dataframe used %.2fGB/%.2fGB", df_mem, mem_limit)

                # Store and reset df if next chunk surpasses allowed memory usage
                if df_mem + df_mem / (i + 1) > mem_limit * 0.5:
                    self.store_dataframe(df, model, details)
                    logger.info(
                        "Loaded %d/%d (%.2f%%) rows",
                        df.shape[0],
                        total_rows,
                        df.shape[0] / total_rows * 100,
                    )
                    df = df.iloc[0:0]

            self.store_dataframe(df, model, details)

    def populate_database(self, table: str) -> None:
        """
        populates the specified tables of the database or all tables if none
        are provided

        Args:
            table:  table to populate. defaults to None.

        Raises:
            CommandError: if no table matches input
        """

        table = table and str(table).lower().capitalize()
        if table not in dataset_details.keys():
            CommandError(f'No table matching "{table}" was found.')

        try:
            for model, details in dataset_details.items():
                if not table or table == model:
                    self.populate_table(getattr(imdb.models, model), details)
        except Exception as e:
            logger.error(e)
