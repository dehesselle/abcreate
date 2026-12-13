# SPDX-FileCopyrightText: 2025 René de Hesselle <dehesselle@web.de>
#
# SPDX-License-Identifier: GPL-2.0-or-later

import logging
import re
import subprocess
from enum import Enum
from pathlib import Path
from shutil import copy
from tempfile import TemporaryDirectory
from typing import Dict, List, Set

from .path import path_relative_to

log = logging.getLogger("linkedobj")


class LinkedObject:
    class SystemLinkPath(Enum):
        SYSTEM = "/System"
        USR = "/usr"

    class RelativeLinkPath(Enum):
        EXECUTABLE_PATH = "@executable_path"
        LOADER_PATH = "@loader_path"
        RPATH = "@rpath"

    resolved_rpaths: Dict[Path, None] = dict()  # "ordered set" replacement

    @classmethod
    def is_framework(cls, path: Path) -> bool:
        return ".framework/" in path.as_posix()

    @classmethod
    def is_relative_path(cls, path: Path, relative_to=str()) -> bool:
        if relative_to:
            return path.is_relative_to(relative_to)
        else:
            return (
                path.parts[0] in [item.value for item in LinkedObject.RelativeLinkPath]
                or not path.parent.is_absolute()
            )

    @classmethod
    def is_system_path(cls, path: Path) -> bool:
        # Why 0:2? the leading slash counts as part
        return "".join(path.parts[0:2]) in [item.value for item in cls.SystemLinkPath]

    def __init__(self, path: Path):
        self.path = path
        self._signature_checked = False
        self.populate_resolved_rpaths()

    def _make_absolute(self, path: Path) -> Path:
        if LinkedObject.is_relative_path(path) and not LinkedObject.is_framework(path):
            if LinkedObject.is_relative_path(
                path, LinkedObject.RelativeLinkPath.RPATH.value
            ):
                for rpath in self.resolved_rpaths.keys():
                    potential_path = rpath / "/".join(path.parts[1:])
                    if potential_path.is_file():
                        return potential_path
                log.error(f"failed to resolve rpath for {path}")
                return path
            else:
                match self.path.parent.name:
                    case "bin":
                        return self.path.parent.parent / "lib" / path.name
                    case _:
                        return self.path.parent / path.name
        else:
            return path

    def _otool(self, *args: str) -> List[str]:
        """Run ``otool`` and return its output.

        Parameters
        ----------
        *args : str
            The arguments for the ``otool`` command.

        Returns
        -------
        List[str]
            The commmand's stdout as list of strings.
        """
        try:
            sp = subprocess.run(
                ["/usr/bin/otool", *args, self.path],
                capture_output=True,
                encoding="utf-8",
            )
            sp.check_returncode()
            return sp.stdout.splitlines()
        except subprocess.CalledProcessError:
            log.error(f"otool {' '.join(args)} failed for {self.path}")
            return list()

    def _ensure_linker_signature(self) -> None:
        """Replace an ad-hoc signature with a linker signature.

        On arm64 every binary needs a valid signature. The linker signs what it
        links ("linker-signed") and install_name_tool keeps those signatures
        valid. Other signatures, e.g. the plain ad-hoc ones of conda packages,
        are invalidated by install_name_tool. So we turn them into linker
        signatures before the first change. Unsigned binaries (x86_64) stay
        unsigned.
        """
        if self._signature_checked:
            return
        self._signature_checked = True

        sp = subprocess.run(
            ["/usr/bin/codesign", "--display", "--verbose", self.path],
            capture_output=True,
            encoding="utf-8",
        )
        if sp.returncode != 0:
            log.debug(f"not signed: {self.path}")
            return
        # codesign writes this to stderr:
        # "CodeDirectory v=20400 size=682 flags=0x2(adhoc) hashes=15+2 ..."
        match = re.search(r"flags=0x[0-9a-f]+\(([^)]*)\)", sp.stderr)
        if match and "linker-signed" in match.group(1).split(","):
            return

        log.debug(f"replacing signature with linker signature: {self.path}")
        # Sign a copy outside the bundle to prevent codesign from treating
        # the main executable as the whole bundle.
        with TemporaryDirectory() as tmp_dir:
            tmp_path = Path(tmp_dir) / self.path.name
            copy(self.path, tmp_path)
            try:
                subprocess.run(
                    [
                        "/usr/bin/codesign",
                        "--force",
                        "--sign",
                        "-",
                        "--options",
                        "linker-signed",
                        tmp_path,
                    ],
                    capture_output=True,
                    encoding="utf-8",
                ).check_returncode()
                copy(tmp_path, self.path)
            except subprocess.CalledProcessError:
                log.error(f"failed to replace signature for {self.path}")

    def _install_name_tool(self, *args: str) -> list:
        self._ensure_linker_signature()
        try:
            sp = subprocess.run(
                ["/usr/bin/install_name_tool", *args, self.path],
                capture_output=True,
                encoding="utf-8",
            )
            sp.check_returncode()
            return sp.stdout.splitlines()
        except subprocess.CalledProcessError:
            log.error(f"install_name_tool {' '.join(args)} failed for {self.path}")
            return list()

    @property
    def install_name(self) -> str:
        result = self._otool("-D")
        return result[1] if len(result) == 2 else ""

    @install_name.setter
    def install_name(self, install_name: str):
        self._install_name_tool("-id", install_name)

    @property
    def rpaths(self) -> List[str]:
        # Strings instead of Path objects because Path drops a trailing slash
        # (e.g. "@loader_path/"), but install_name_tool needs the exact value.
        result = list()
        line_iter = iter(self._otool("-l"))
        for line in line_iter:
            if re.match(r"\s+cmd LC_RPATH", line):
                next(line_iter)
                if match := re.match(r"\s+path (.+) \(offset.+", next(line_iter)):
                    result.append(match.group(1))
        return result

    def populate_resolved_rpaths(self) -> None:
        for rpath in map(Path, self.rpaths):
            if rpath.parts[0] in (
                LinkedObject.RelativeLinkPath.LOADER_PATH.value,
                LinkedObject.RelativeLinkPath.EXECUTABLE_PATH.value,
            ):
                LinkedObject.resolved_rpaths[
                    (self.path.parent / "/".join(rpath.parts[1:])).resolve()
                ] = None
            elif rpath.is_absolute():
                LinkedObject.resolved_rpaths[rpath] = None

    def add_rpath(self, rpath: str):
        self._install_name_tool("-add_rpath", rpath)

    def change_one_dependant_install_name(self, install_name: str):
        if libs := [
            lib for lib in self.depends_on() if Path(install_name).name in str(lib)
        ]:
            self._install_name_tool("-change", str(libs[0]), install_name)

    def change_dependent_install_names(self, install_name: Path, lib_dir: Path):
        # Create a list of of all libraries in lib_dir and in the first level
        # of subdirectories (excluding frameworks).
        libraries = list()
        libraries.extend(lib_dir.glob("*.[dylib so]*"))
        for path in lib_dir.iterdir():
            if path.is_dir() and path.suffix != ".framework":
                libraries.extend(path.glob("*.[dylib so]*"))

        # Match the libraries that self depends on to that list above and
        # change install name accordingly.
        for dependent_library in self.depends_on():
            if matched_library := next(
                (_ for _ in libraries if dependent_library.name in _.name), None
            ):
                desired_install_name = install_name / matched_library.relative_to(
                    lib_dir
                )
                if dependent_library == desired_install_name:
                    # nothing to do if the reference is already correct
                    continue
                self._install_name_tool(
                    "-change", str(dependent_library), str(desired_install_name)
                )

    def clear_rpath(self):
        for rpath in self.rpaths:
            self._install_name_tool("-delete_rpath", rpath)

    def depends_on(self, exclude_system: bool = False) -> List[Path]:
        result = list()

        if LinkedObject.is_framework(self.path):
            log.debug(f"intentionally skipping framework library {self.path}")
        else:
            skip_lines = 2 if self.install_name else 1
            for line in self._otool("-L")[skip_lines:]:
                # This matches only dylibs:
                # match = re.match("\t(.+\.dylib)", line)
                # This will match everything:
                if match := re.match(r"\t(.+) \(compatibility", line):
                    library = Path(match.group(1))
                    if exclude_system:
                        if not LinkedObject.is_system_path(library):
                            result.append(library)
                    else:
                        result.append(library)
        return result

    def flattened_dependency_tree(
        self, exclude_system: bool = False, _visited: Set[Path] | None = None
    ) -> List[Path]:
        """Return all dependencies, each one listed after its own dependencies.

        This order allows installing the libraries one by one: when a library
        is installed, its dependencies are already there.
        """
        if _visited is None:
            _visited = set()
        result = list()
        for direct_dependency in self.depends_on(exclude_system):
            direct_dependency = self._make_absolute(direct_dependency)
            if LinkedObject.is_relative_path(
                direct_dependency, LinkedObject.RelativeLinkPath.RPATH.value
            ) and not LinkedObject.is_framework(direct_dependency):
                # failed to resolve (already logged), nothing to recurse into
                continue
            if direct_dependency not in _visited:
                _visited.add(direct_dependency)
                result.extend(
                    LinkedObject(direct_dependency).flattened_dependency_tree(
                        exclude_system, _visited
                    )
                )
                result.append(direct_dependency)
        return result
