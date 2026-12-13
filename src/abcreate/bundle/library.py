# SPDX-FileCopyrightText: 2025 René de Hesselle <dehesselle@web.de>
#
# SPDX-License-Identifier: GPL-2.0-or-later

import logging
from pathlib import Path
from shutil import copy

from pydantic_xml import BaseXmlModel

from abcreate.path import path_relative_to
from abcreate.linkedobject import LinkedObject

log = logging.getLogger("library")


class Library(BaseXmlModel):
    source_path: Path

    @property
    def is_framework(self) -> bool:
        return any(".framework" in part for part in self.source_path.parts)

    def install(
        self,
        bundle_dir: Path,
        install_prefix: Path,
        flatten: bool = False,
        pull_dependencies: bool = True,
    ):
        target_dir = bundle_dir / "Contents" / "Frameworks"
        if not target_dir.exists():
            log.debug(f"creating {target_dir}")
            target_dir.mkdir(parents=True)

        for source_path in (install_prefix / "lib" / self.source_path.parent).glob(
            self.source_path.name
        ):
            if source_path.exists():
                if flatten:
                    target_path = target_dir / source_path.name
                else:
                    target_path = target_dir / path_relative_to(source_path, "lib")
                if target_path.exists():
                    pass
                    # log.debug(f"will not overwrite {target_path}")
                else:
                    if not target_path.parent.exists():
                        # for subdirectories in the libraries directory
                        target_path.parent.mkdir(parents=True)

                    log.debug(f"copy {source_path} to {target_path}")
                    copy(source_path, target_path)

                    if pull_dependencies:
                        linked_object = LinkedObject(source_path)
                        for path in linked_object.flattened_dependency_tree(
                            exclude_system=True
                        ):
                            library = Library(source_path=path)
                            if library.is_framework:
                                # frameworks are taken care of separately
                                log.debug(
                                    f"intentionally skipping framework library {library.source_path}"
                                )
                            else:
                                # pull_dependencies=False
                                #     we are already inside the flattened tree, no
                                #     need to pull the library's dependencies again
                                library.install(
                                    bundle_dir, install_prefix, pull_dependencies=False
                                )

                    # adjust install names
                    linked_object = LinkedObject(target_path)
                    linked_object.clear_rpath()
                    # construct the desired install_name but only update if it
                    # differs from what is already there
                    if current_install_name := linked_object.install_name:
                        desired_install_name = (
                            Path("@rpath") / target_path.relative_to(target_dir)
                        ).as_posix()
                        if current_install_name != desired_install_name:
                            linked_object.install_name = desired_install_name
                    loader_path = Path("@loader_path")
                    if not flatten:
                        # take care of nested directory structure
                        for _ in range(
                            len(path_relative_to(source_path, "lib").parts) - 1
                        ):
                            loader_path /= ".."
                    linked_object.add_rpath(loader_path.as_posix())
                    linked_object.change_dependent_install_names(
                        Path("@rpath"), target_dir
                    )
            else:
                log.error(f"cannot locate {self.source_path}")
