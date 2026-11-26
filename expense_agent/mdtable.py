"""Markdown table cells, adapted from the project's shared export skill."""

import re


def split_cells(line):
    text = line.strip().removeprefix("|").removesuffix("|")
    return [cell.strip().replace(r"\|", "|") for cell in re.split(r"(?<!\\)\|", text)]
