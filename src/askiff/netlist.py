from typing import TYPE_CHECKING, Any, Final, cast

from askiff._auto_serde import AutoSerde, AutoSerdeFile, F
from askiff._sexpr import Sexpr
from askiff.common import PinTypePCB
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
    netclass: list[str] = F(lambda: ["Default"], flatten=True, name="class")
    nodes: list[NetNode] = F(flatten=True, name="node")
    """List of nodes (component pins) connected to this net"""


class NetListFile(AutoSerdeFile):
    """Represents a `.net` file"""

    _askiff_key: Final[str] = "export"  # type: ignore

    fs_ext: Final[str] = F(".net", skip=True)  # type: ignore # ty:ignore[override-of-final-variable]
    """File name extension"""

    version: str = Version.DEFAULT.netlist

    _design: Sexpr = F()
    _components: Sexpr = F()
    _groups: Sexpr = F()
    _variants: Sexpr = F()
    _libparts: Sexpr = F()
    _libraries: Sexpr = F()
    nets: list[Net] = F()
