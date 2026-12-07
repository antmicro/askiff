from __future__ import annotations

import logging
from collections.abc import Callable, Generator
from copy import deepcopy
from os import PathLike
from pathlib import Path
from threading import RLock
from typing import Any, Generic, Self, TypeVar, overload

from askiff.common import LibId

from ._auto_serde import AutoSerdeFile
from .board import Board
from .const import TRACE, TRACE_DIS, Version
from .dru import DesignRulesFile
from .footprint import FootprintFile, FootprintLibraryTable
from .kicad_pro_file import KicadProFile
from .schematic import Schematic
from .symbol import SymbolDefinition, SymbolFile, SymbolLibraryTable

logging.addLevelName(TRACE_DIS, "TRACE_DIS")
logging.addLevelName(TRACE, "TRACE")

log = logging.getLogger(__name__)

T = TypeVar("T")

TInstance = TypeVar("TInstance")
"""Should be set to the class it's used in when defining the attribute"""


class Lazy(Generic[T, TInstance]):
    """
    A descriptor used for generic lazy loading.
    https://docs.python.org/3/reference/datamodel.html#descriptors
    """

    name: str
    f: Callable[[TInstance], T]
    instance_values: dict[TInstance, T]

    def __init__(self, f: Callable[[TInstance], T]) -> None:
        self.f = f
        self.instance_values = {}

    def __set_name__(self, _owner: type[TInstance], name: str) -> None:
        self.name = name

    @overload
    def __get__(self, instance: None, _owner: type[TInstance]) -> Lazy:
        """Called when the class attribute is accessed"""

    @overload
    def __get__(self, instance: TInstance, _owner: type[TInstance]) -> T:
        """Called when the instance attribute is accessed"""

    def __get__(self, instance: TInstance | None, _owner: type[TInstance]) -> Lazy | T:
        if instance is None:
            raise Exception("Can't access class attribute")

        try:
            value = self.instance_values.pop(instance)
        except KeyError:
            value = self.f(instance)

        setattr(instance, self.name, value)
        return value

    def __set__(self, instance: TInstance, value: T) -> None:
        self.instance_values[instance] = value


TFile = TypeVar("TFile", bound=AutoSerdeFile)


class _LazyFile(Generic[TFile]):
    """Thread-safe lazy loader for KiCad files.
    Defers loading until first access, supporting transparent attribute access and saving relative to a root path.
    """

    fs_path: Path
    """Path to the KiCad file on disk."""
    _value: Path | TFile
    """Path to the KiCad file OR parsed file."""
    _lock: RLock
    _inner_cls: type[TFile]

    def __init__(
        self, inner_cls: type[TFile], fs_path: PathLike, force_load: bool = False, value: TFile | None = None
    ) -> None:
        """Initializes the lazy loader. Loads the file immediately if `force_load` is True"""
        fs_path = Path(fs_path)
        object.__setattr__(self, "_inner_cls", inner_cls)
        if not fs_path.exists() and value is None:
            raise FileNotFoundError(value)
        object.__setattr__(self, "fs_path", fs_path)
        object.__setattr__(self, "_value", fs_path if value is None else value)
        object.__setattr__(self, "_lock", RLock())
        if force_load:
            self._load()

    def _load(self) -> TFile:
        # Fast path (already loaded)
        """Loads and returns the underlying file object, caching the result after the first access.
        Uses thread-safe loading with a lock to prevent concurrent access during loading."""
        if isinstance(self._value, self._inner_cls):
            return self._value

        # Slow path (needs loading)
        with self._lock:
            # Double-check as before locking, file might get loaded
            if isinstance(self._value, Path):
                loaded = self._inner_cls.from_file(self._value)
                object.__setattr__(self, "_value", loaded)
            return self._value  # type: ignore  # ty:ignore[invalid-return-type]

    # Transparent attribute access
    def __getattr__(self, name: str) -> Any:  # noqa: ANN401
        return getattr(self._load(), name)

    def __setattr__(self, name: str, val: Any) -> None:  # noqa: ANN401
        setattr(self._load(), name, val)

    def __repr__(self) -> str:
        if isinstance(self._value, Path):
            return f"<LazyFile unloaded path={self._value}>"
        return repr(self._value)

    def _to_file_relative(self, path: PathLike | None, initial_root_path: Path) -> None:
        """Saves the file to disk. Does nothing if file has not been loaded

        Arguments:
            path: if provided, files are saved relative to that directory.
                Otherwise, files are saved in their original locations.
            initial_root_path: folder from which original file was loaded,
                used to get relative directory, when saving to different than original path
        """
        path = Path(path) if path else None
        if not self.is_loaded():
            return
        self._value._to_file_relative(path, initial_root_path)  # type: ignore # ty:ignore[unresolved-attribute]

    def is_loaded(self) -> bool:
        """Returns True if the file has been loaded into memory, False if it is still represented as a path."""
        return not isinstance(self._value, Path)


class SymbolLibrary:
    """Manage a KiCad symbol library, loading and saving SymbolDefinition objects from .kicad_sym files.
        Transparently handles both library-per-file and library-per-directory styles

    Examples:
        Create new library & Add new symbol to library
        >>> from askiff.symbol import SymbolDefinition
        >>> from askiff.pro import SymbolLibrary
        >>> new_lib_path = Path("test.kicad_sym")  # library-per-file structure
        >>> # new_lib_path = Path("test") # library-per-folder structure
        >>> lib = SymbolLibrary(new_lib_path)  # Create new library
        >>> new_symbol = SymbolDefinition()  # Create new symbol
        >>> lib["symbol_name"] = new_symbol  # Add new symbol (or modify existing) to library
        >>> lib.save()  # save library changes to disk
        >>> print(new_lib_path.exists())
        True

        Iterate over symbols in library
        >>> # doctest: +SKIP
        >>> from askiff.pro import SymbolLibrary
        >>> lib = SymbolLibrary("path/to/library")  # Load library
        >>> for sym in lib.symbols:
        >>>     print(sym.lib_id)

        Get symbol by name & modify it in library
        >>> # doctest: +SKIP
        >>> from askiff.pro import SymbolLibrary
        >>> lib = SymbolLibrary("path/to/library")  # Load library
        >>> sym = lib["symbol_name"]
        >>> sym.in_bom = False
        >>> lib.save()
    """

    fs_path: Path
    """Path to library directory or file file."""
    __initial_path: Path
    """Original file path this library was loaded from."""
    objects: list[_LazyFile[SymbolFile]]
    """List of lazy-loaded files in the library"""
    name: str
    """Library name"""

    def __init__(self, fs_path: PathLike) -> None:
        """Initialize an SymbolLibrary instance.

        Args:
            path: Path to the library directory or library file (`kicad_sym`).
        """
        fs_path = Path(fs_path)
        self.fs_path = fs_path
        self.name = fs_path.stem
        self.__initial_path = fs_path
        self.objects = []

    def load(self, force: bool = False) -> Self:
        """Lazy-load symbol library

        Transparently handles both library-per-file and library-per-directory styles,
        depending if library path points to directory or a `.kicad_sym` file

        Args:
            force: if `True`, immediately load lazy-loaded files

        Returns:
            Self, for method chaining.
        """
        if self.fs_path.suffix == ".kicad_sym" and self.fs_path.exists():
            self.objects = [_LazyFile(SymbolFile, self.fs_path, force)]
            return self

        self.objects = []
        for path in self.fs_path.glob("*.kicad_sym"):
            self.objects.append(_LazyFile(SymbolFile, path, force))
        return self

    def symbols(self) -> Generator[SymbolDefinition]:
        """Returns a generator yielding all symbols contained within the library."""
        for o in self.objects:
            yield from o.symbols

    def save(self, path: PathLike | None = None) -> None:
        """Saves all library symbol objects managed by this instance to disk.

        Arguments:
            path: if provided, files are saved relative to that directory.
                Otherwise, files are saved in their original locations."""
        path = Path(path) if path else None
        for o in self.objects:
            o._to_file_relative(path, self.__initial_path)

    def _get_symbol(self, lib_id: str) -> SymbolDefinition | None:
        return next((sym for sym in self.symbols() if sym.lib_id.name == lib_id), None)

    def _resolve_extends(self, symbol: SymbolDefinition) -> SymbolDefinition:
        """
        Resolve properties from the symbol's parent based on the symbol's `extends` key.
        Parent symbol aspects (graphics) are copied to the resolved symbol if required.

        Args:
            symbol: the symbol to be resolved

        Returns:
            the modified `symbol`, for method chaining
        """
        if not symbol.extends:
            return symbol

        symbol_parent = self._get_symbol(symbol.extends)
        if not symbol_parent:
            log.warning(f"Invalid `extends` value for symbol {symbol.lib_id} - couldn't find symbol {symbol.extends}")
            return symbol

        aspects = []
        for aspect in symbol_parent.aspects:
            aspect = deepcopy(aspect)
            aspect.lib_id = LibId(
                symbol.lib_id.library, symbol.lib_id.name + aspect.lib_id.name.removeprefix(symbol_parent.lib_id.name)
            )
            aspects.append(aspect)

        symbol.aspects = aspects
        symbol.extends = None
        return symbol

    def __getitem__(self, index: str) -> SymbolDefinition:
        sym = self._get_symbol(index)

        if sym:
            self._resolve_extends(sym)
            return sym

        raise ValueError(f"symbol {index} doesn't exist in library {self.name}")

    def __setitem__(self, index: str, value: SymbolDefinition) -> None:
        value.lib_id.name = index
        for sym in self.symbols():
            if sym.lib_id.name == index:
                sym = value
                return

        # Add footprint to library
        if self.fs_path.suffix == ".kicad_sym":
            # Multiple symbols per file library style
            if self.objects:
                self.objects[0].symbols.append(value)
            else:
                sym_file = SymbolFile(fs_path=self.fs_path)
                sym_file.symbols.append(value)
                self.objects.append(_LazyFile(SymbolFile, fs_path=self.fs_path, value=sym_file))
        else:
            # Symbol per file library style
            path = self.fs_path / f"{index}.kicad_sym"
            sym_file = SymbolFile(fs_path=path)
            sym_file.symbols.append(value)
            self.objects.append(_LazyFile(SymbolFile, fs_path=path, value=sym_file))


class FootprintLibrary:
    """Manage a KiCad footprint library, loading and saving FootprintFile objects from .kicad_mod files.

    Examples:
        Create new library & Add new footprint to library
        >>> from askiff.footprint import FootprintFile
        >>> from askiff.pro import FootprintLibrary
        >>> new_lib_path = Path("path/to/library/folder")
        >>> lib = FootprintLibrary(new_lib_path)  # Create new library
        >>> new_fp = FootprintFile()  # Create new footprint
        >>> lib["footprint_name"] = new_fp  # Add new footprint (or modify existing) to library
        >>> lib.save()  # save library changes to disk
        >>> print(new_lib_path.exists())
        True

        Iterate over footprints in library
        >>> # doctest: +SKIP
        >>> from askiff.pro import FootprintLibrary
        >>> lib = FootprintLibrary("path/to/library")  # Load library
        >>> for fp in lib.objects:
        >>>     print(fp.lib_id)

        Get footprint by name & modify it in library
        >>> # doctest: +SKIP
        >>> from askiff.pro import FootprintLibrary
        >>> lib = FootprintLibrary("path/to/library")  # Load library
        >>> fp = lib["footprint_name"]
        >>> fp.attributes.board_only = False
        >>> lib.save()
    """

    fs_path: Path
    """Path to the footprint library directory."""
    __initial_path: Path
    """Original path to the footprint library directory."""
    objects: list[_LazyFile[FootprintFile]]
    """List of lazy-loaded footprint files in the library."""
    name: str
    """Library name"""

    def __init__(self, fs_path: PathLike) -> None:
        """Initialize an FootprintLibrary instance

        Args:
            path: Path to library folder
        """
        fs_path = Path(fs_path)
        self.fs_path = fs_path
        self.name = fs_path.stem
        self.__initial_path = fs_path
        self.objects = []

    def load(self, force: bool = False) -> Self:
        """Lazy-load footprint files from the library directory.

        Discovers all `.kicad_mod` files found in the library path and creates lazy-loaded `_LazyFile` objects for each

        Args:
            force: if `True`, immediately load lazy-loaded files

        Returns:
            Self, for method chaining.
        """
        self.objects = []
        for path in self.fs_path.glob("*.kicad_mod"):
            self.objects.append(_LazyFile(FootprintFile, path, force))
        return self

    def save(self, path: PathLike | None = None) -> None:
        """Saves all library footprint objects managed by this instance to disk.

        Arguments:
            path: if provided, files are saved relative to that directory.
                Otherwise, files are saved in their original locations."""
        path = Path(path) if path else None
        for o in self.objects:
            o._to_file_relative(path, self.__initial_path)

    def __getitem__(self, index: str) -> FootprintFile:
        return next(fp for fp in self.objects if fp.lib_id.name == index)._load()

    def __setitem__(self, index: str, value: FootprintFile) -> None:
        value.lib_id.name = index
        for fp in self.objects:
            if fp.lib_id.name == index:
                fp._value = value
                return

        # Add footprint to library
        self.objects.append(_LazyFile(FootprintFile, fs_path=self.fs_path / f"{index}.kicad_mod", value=value))


class Project:
    """Manage KiCad project files in a directory

    Automatically discovers and lazy loads found schematics, PCBs, footprints, and symbols.

    Examples:

        >>> # doctest: +SKIP
        >>> from askiff import Project
        >>>
        >>> # Load a KiCad project
        >>> project = Project("path/to/project").load()
        >>>
        >>> # Load footprint (from project library)
        >>> footprint = project.fp["ResistorLib"]["Resistor0402"]
        >>>
        >>> # Add footprint to board
        >>> project.pcb[0].add_footprint(footprint, reference="R1", position=Position(15, 20))
        >>>
        >>> # Save the project
        >>> project.save()
    """

    fs_path: Path
    """Path to project's folder"""

    __initial_path: Path
    """Path from which the project was loaded"""

    _version: type[Version.BaseVer] | None

    pro: KicadProFile | None
    """kicad_pro file  data"""
    pcb: list[Board]
    """PCB files in the KiCad project directory"""
    sch: list[Schematic]
    """Schematic files in the KiCad project"""
    dru: list[DesignRulesFile]
    """Design Rules files in the KiCad project"""

    pcb_root: Board | None = None
    """Main PCB file"""
    sch_root: Schematic | None = None
    """Main Schematic file"""
    dru_root: DesignRulesFile | None = None
    """Main Design Rules file"""

    _variables: dict[str, str]
    _env_variables_loaded: bool

    lib: ProjectLibrary

    def __init__(self, fs_path: PathLike) -> None:
        """Initialize an Project instance for managing KiCad project files in the given directory path.
        Sets up internal state including the project directory, initial path, and default project variables.

        Args:
            fs_path: Path to the KiCad project directory.
        """
        fs_path = Path(fs_path)
        self.fs_path = fs_path

        if fs_path.is_dir():
            self.__discover_kicad_pro()
        else:
            self.pro = KicadProFile(fs_path)

        self.__initial_path = fs_path
        self.lib = ProjectLibrary(self)
        self._variables = {"KIPRJMOD": str(fs_path)}
        self._env_variables_loaded = False
        self.sch = []
        self.pcb = []
        self._version = None

    def __discover_kicad_pro(self) -> None:
        kicad_pro_paths = list(self.fs_path.glob("*.kicad_pro"))
        self.pro = KicadProFile(kicad_pro_paths[0]) if len(kicad_pro_paths) == 1 else None

    @property
    def kicad_pro_path(self) -> Path | None:
        return self.pro.fs_path if self.pro else None

    @kicad_pro_path.setter
    def kicad_pro_path(self, value: Path | None) -> None:
        if value:
            self.pro = KicadProFile(value)
        else:
            self.pro = None

    @property
    def project_name(self) -> str | None:
        return self.pro.project_name if self.pro else None

    @project_name.setter
    def project_name(self, value: str | None) -> None:
        if value and self.pro:
            self.pro.project_name = value

    @property
    def fp(self) -> dict[str, FootprintLibrary]:
        return self.lib.local_fp

    @property
    def fp_lib_table(self) -> FootprintLibraryTable | None:
        return self.lib.local_fp_lib_table or None

    @property
    def sym(self) -> dict[str, SymbolLibrary]:
        return self.lib.local_sym

    @property
    def sym_lib_table(self) -> SymbolLibraryTable | None:
        return self.lib.local_sym_lib_table or None

    @property
    def version(self) -> type[Version.BaseVer] | None:
        """
        The KiCad project's version.
        On first access, loads the root schematic and PCB file and chooses the newer version.
        """
        if self._version:
            return self._version

        versions: list[type[Version.BaseVer] | None] = []

        if self.sch_root:
            versions.append(Version.from_file_version(self.sch_root.version, "sch"))

        if self.pcb_root:
            versions.append(Version.from_file_version(self.pcb_root.version, "pcb"))

        self._version = max((v for v in versions if v is not None), key=lambda v: v.major, default=None)
        return self._version

    @property
    def variables(self) -> dict[str, str]:
        """The KiCad project's variables, including global environment variables"""
        if not self._env_variables_loaded and self.version:
            self._variables = self.version.env_variables() | self._variables
            self._env_variables_loaded = True

        return self._variables

    def resolve_var(self, string: str) -> str:
        """Resolves variables in a string by replacing placeholders of the form `${var}`
        with their corresponding values from the project's variables dictionary."""
        for var, subst in self.variables.items():
            string = string.replace("${" + var + "}", subst)
        return string

    def __discover_child_sch(self, sch: Path, force: bool = False) -> None:
        """Discover and load schematic files referenced by a KiCad project.
        Recursively loads child schematics based on hierarchical sub-sheets, avoiding duplicate loads."""
        if sch.exists():
            sch_file = _LazyFile(Schematic, sch, force)
            self.sch.append(sch_file)  # type: ignore # ty:ignore[invalid-argument-type]
            for sheet in sch_file.sheets:
                child_sch_path = sch.parent / sheet.properties.get("Sheetfile").value
                if [True for sch in self.sch if child_sch_path == sch.fs_path]:
                    # if file already loaded, skip it
                    continue
                self.__discover_child_sch(child_sch_path, force)

    __T = TypeVar("__T", bound=AutoSerdeFile)

    def __load_all_files_of_type(self, typ: type[__T], store: list[__T], force: bool) -> __T | None:
        """Load all files of specific type from projects directory"""
        for path in self.fs_path.glob("*" + typ.fs_ext):
            store.append(_LazyFile(typ, path, force))  # type: ignore  # ty:ignore[invalid-argument-type]
        return next(iter(store), None)

    def new(
        self,
        project_name: str,
        version: type[Version.BaseVer] | None = None,
        *,
        strict: bool = True,
        force: bool = False,
    ) -> Self:
        """Create a new KiCad project in `Project.fs_path` directory.

        Args:
            project_name: the project's name
            version: the version of KiCad file format to be used in the project
            strict: if `True`, raise exceptions if project already exists
            force: if `True`, immediately load lazy-loaded library files
        """
        if strict and self.fs_path.exists():
            if not self.fs_path.is_dir():
                raise ValueError("Project directory is not a directory!")

            if next(self.fs_path.iterdir(), False):
                raise ValueError("Project directory is not empty!")

        if not version:
            version = Version.DEFAULT

        self._version = version

        self.pro = KicadProFile(self.fs_path / f"{project_name}.kicad_pro", kicad_pro_json={})
        self.pro.save()

        sch_root_path = self.pro.fs_path.with_suffix(".kicad_sch")
        sch = Schematic(fs_path=sch_root_path, version=version.sch)
        sch.to_file()
        self.sch_root = _LazyFile(Schematic, sch_root_path, force_load=True, value=sch)  # type: ignore  # ty:ignore[invalid-assignment]
        self.sch = [self.sch_root]  # type: ignore  # ty:ignore[invalid-assignment]

        pcb_root_path = self.pro.fs_path.with_suffix(".kicad_pcb")
        pcb = Board(fs_path=pcb_root_path, version=version.pcb)
        pcb.to_file()
        self.pcb_root = _LazyFile(Board, sch_root_path, force_load=True, value=pcb)  # type: ignore  # ty:ignore[invalid-assignment]
        self.pcb = [self.pcb_root]  # type: ignore  # ty:ignore[invalid-assignment]

        self.dru_root = None
        self.dru = []

        return self

    def load(self, force: bool = False) -> Self:
        """Discover project relevant files in `Project.path` directory.

        Loads schematics (to discover hierarchy) and library tables.
        Initializes lazy-loaders for PCB & library files

        Args:
            force: if `True`, immediately load lazy-loaded files
        """
        self.__discover_kicad_pro()

        self.sch_root, self.pcb_root, self.dru_root = None, None, None
        self.sch, self.pcb, self.dru = [], [], []

        if self.kicad_pro_path:
            sch_root_path = self.kicad_pro_path.with_suffix(".kicad_sch")
            if sch_root_path.exists():
                self.__discover_child_sch(sch_root_path, force)
                self.sch_root = next(iter(self.sch), None)
            else:
                log.warning(f"Projects schematic file not found! Expected: {sch_root_path}")

            pcb_root_path = self.kicad_pro_path.with_suffix(".kicad_pcb")
            if pcb_root_path.exists():
                self.pcb_root = _LazyFile(Board, pcb_root_path, force)  # type: ignore  # ty:ignore[invalid-assignment]
                self.pcb = [self.pcb_root]  # type: ignore  # ty:ignore[invalid-assignment]
            else:
                log.warning(f"Projects PCB file not found! Expected: {pcb_root_path}")

            dru_root_path = self.kicad_pro_path.with_suffix(".kicad_dru")
            if dru_root_path.exists():
                self.dru_root = _LazyFile(DesignRulesFile, dru_root_path, force)  # type: ignore  # ty:ignore[invalid-assignment]
                self.dru = [self.dru_root]  # type: ignore  # ty:ignore[invalid-assignment]
        else:
            # If there is not project file, load all kicad files in directory
            self.sch_root = self.__load_all_files_of_type(Schematic, self.sch, force)
            self.pcb_root = self.__load_all_files_of_type(Board, self.pcb, force)
            self.dru_root = self.__load_all_files_of_type(DesignRulesFile, self.dru, force)

        return self

    def save(self, path: PathLike | None = None) -> None:
        """Saves all loaded KiCad files managed by this instance to disk.

        Args:
            path: if provided, files are saved relative to that directory.
                Otherwise, files are saved in their original locations."""
        path = Path(path) if path else None

        if self.pro:
            pro_save_path = path / f"{self.project_name}.kicad_pro" if path else self.kicad_pro_path
            self.pro.save(pro_save_path)

        for pcb in self.pcb:
            pcb._to_file_relative(path, self.__initial_path)

        for sch in self.sch:
            sch._to_file_relative(path, self.__initial_path)

        for dru in self.dru:
            dru._to_file_relative(path, self.__initial_path)

        self.lib.save()


TLibTable = TypeVar("TLibTable", FootprintLibraryTable, SymbolLibraryTable)
TLibrary = TypeVar("TLibrary", FootprintLibrary, SymbolLibrary)


class LazyLibrary(Lazy[dict[str, TLibrary], "ProjectLibrary"]):
    def __init__(self, lib_type: type[TLibrary], lib_table: str) -> None:
        super().__init__(
            lambda self: (
                self._load_library(getattr(self, lib_table), lib_type, force=False)  # type:ignore[arg-type]
                if getattr(self, lib_table)
                else {}
            )
        )


class LazyLibraryTable(Lazy[TLibTable | None, "ProjectLibrary"]):
    def __init__(self, lib_table_type: type[TLibTable], lib_table: Callable[[ProjectLibrary], Path | None]) -> None:
        def load(lib: ProjectLibrary) -> TLibTable | None:
            lib_table_path = lib_table(lib)
            return lib._load_lib_table(lib_table_path, lib_table_type) if lib_table_path else None

        super().__init__(load)  # type: ignore[arg-type]


class ProjectLibrary:
    project: Project

    local_fp = LazyLibrary(FootprintLibrary, "local_fp_lib_table")
    """Lazy loaded footprint libraries"""
    local_fp_lib_table = LazyLibraryTable(FootprintLibraryTable, lambda self: self.project.fs_path)
    """Footprint library table file contents"""

    local_sym = LazyLibrary(SymbolLibrary, "local_sym_lib_table")
    """Lazy loaded symbol libraries"""
    local_sym_lib_table = LazyLibraryTable(SymbolLibraryTable, lambda self: self.project.fs_path)
    """Symbol library table file contents"""

    global_fp = LazyLibrary(FootprintLibrary, "global_fp_lib_table")
    """Lazy loaded global footprint libraries"""
    global_fp_lib_table = LazyLibraryTable(
        FootprintLibraryTable, lambda self: self.project.version.kicad_config_path() if self.project.version else None
    )
    """Global footprint library table file contents"""

    global_sym = LazyLibrary(SymbolLibrary, "global_sym_lib_table")
    """Lazy loaded global symbol libraries"""
    global_sym_lib_table = LazyLibraryTable(
        SymbolLibraryTable, lambda self: self.project.version.kicad_config_path() if self.project.version else None
    )
    """Global symbol library table file contents"""

    def __init__(
        self,
        project: Project,
        *,
        fp_lib_table: FootprintLibraryTable | None = None,
        sym_lib_table: SymbolLibraryTable | None = None,
    ) -> None:
        self.project = project

        if fp_lib_table:
            self.local_fp_lib_table = fp_lib_table

        if sym_lib_table:
            self.local_sym_lib_table = sym_lib_table

    @property
    def fp(self) -> Generator[tuple[str, FootprintLibrary]]:
        yield from self.local_fp.items()
        yield from self.global_fp.items()

    @property
    def sym(self) -> Generator[tuple[str, SymbolLibrary]]:
        yield from self.local_sym.items()
        yield from self.global_sym.items()

    def _load_lib_table(self, table_dir: Path, table_cls: type[TLibTable]) -> TLibTable:
        table_path = table_dir / table_cls.FILENAME
        return table_cls.from_file(table_path) if table_path.exists() else table_cls()

    def _load_library(self, lib_table: TLibTable, lib_cls: type[TLibrary], *, force: bool) -> dict[str, TLibrary]:
        return {
            lib.name: lib_cls(Path(self.project.resolve_var(lib.uri))).load(force)  # ty:ignore[invalid-argument-type]
            for lib in lib_table.lib
        }

    def save(self, path: PathLike | None = None) -> None:
        for fp_lib in self.local_fp.values():
            if path and fp_lib._FootprintLibrary__initial_path.is_relative_to(self.__initial_path):  # type: ignore # ty:ignore[unresolved-attribute]
                file = fp_lib._FootprintLibrary__initial_path.relative_to(self.__initial_path)  # type: ignore  # ty:ignore[unresolved-attribute]
                fp_lib.save(path / file)
            else:
                fp_lib.save()
        for sch_lib in self.local_sym.values():
            if path and sch_lib._SymbolLibrary__initial_path.is_relative_to(self.__initial_path):  # type: ignore # ty:ignore[unresolved-attribute]
                file = sch_lib._SymbolLibrary__initial_path.relative_to(self.__initial_path)  # type: ignore  # ty:ignore[unresolved-attribute]
                sch_lib.save(path / file)
            else:
                sch_lib.save()
