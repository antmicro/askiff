from typing import TYPE_CHECKING, Any, ClassVar, Final, cast

from askiff._auto_serde import AutoSerde, AutoSerdeFile, F
from askiff._sexpr import Sexpr
from askiff.common import PinTypePCB, PropertyList
from askiff.const import Version

if TYPE_CHECKING:  # workaround around ty not allowing Any subclasses assignment to final classes
    F = cast(Any, F)  # type: ignore


class NetNode(AutoSerde):
    ref: str = ""
    """Reference designator of connected component"""
    pin: str = ""
    """Pin number the net is connected to"""
    pinfunction: str = ""
    """Alternative function chosen for connected pin"""
    pintype: PinTypePCB = F()
    """Pin type the net is connected to"""


class Net(AutoSerde):
    """Represents single net - set of connected together nodes"""

    _askiff_key: Final[str] = "net"  # type: ignore
    id: int = F(0, name="code")
    """Numeric identifier of net"""
    name: str = "Unnamed"
    netclass: list[str] = F(flatten=True, name="class")
    nodes: list[NetNode] = F(flatten=True, name="node")
    """List of nodes (component pins) connected to this net"""


class PropertyNetlist(AutoSerde):
    """Stores base object metadata: Reference, Value."""

    _askiff_key: ClassVar[str] = "property"

    name: str = F()
    """Property name such as Reference, Value, Datasheet"""

    value: str = F()
    """Value of the property"""


class Component(AutoSerde):
    """Represents single component"""

    _askiff_key: Final[str] = "comp"  # type: ignore

    ref: str = ""
    value: str = ""
    footprint: str = ""
    datasheet: str = ""
    description: str = ""
    _fields: Sexpr = F()
    _libsource: Sexpr = F()
    properties: PropertyList[PropertyNetlist] = F(lambda: PropertyList(PropertyNetlist), name="property", flatten=True)
    _sheetpath: Sexpr = F()
    _component_classes: Sexpr = F()
    tstamps: str = ""
    _units: Sexpr = F()


class NetListFile(AutoSerdeFile):
    """Represents a `.net` file"""

    _askiff_key: Final[str] = "export"  # type: ignore

    fs_ext: Final[str] = F(".net", skip=True)  # type: ignore # ty:ignore[override-of-final-variable]
    """File name extension"""

    version: str = Version.DEFAULT.netlist

    _design: Sexpr = F()
    components: list[Component] = F()
    _groups: Sexpr = F()
    _variants: Sexpr = F()
    _libparts: Sexpr = F()
    _libraries: Sexpr = F()
    nets: list[Net] = F()
