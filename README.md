# flx_to_kicad

A Python converter that transforms Flux (flux.ai) `.flx` design files into KiCad project files.

## Output files

| File | Description |
|------|-------------|
| `<name>.kicad_pcb` | KiCad PCB layout with footprints, pads, and net assignments |
| `<name>.net` | KiCad netlist (Orcad/pcbnew format) |
| `<name>.kicad_sch` | KiCad 6 schematic with all components and net labels |

## Usage

```bash
python3 flx_to_kicad.py <input.flx> [output_stem]
```

**Examples:**

```bash
# Output files named after the input file (mynlabs-mynvision-accessory.kicad_pcb, etc.)
python3 flx_to_kicad.py mynlabs-mynvision-accessory.flx

# Explicit output stem
python3 flx_to_kicad.py mynlabs-mynvision-accessory.flx mynlabs
```

## Requirements

- Python 3.8+
- No external dependencies (standard library only)

## How it works

### PCB (`build_kicad_pcb`)
- Reads `pcbLayoutNodes` for footprint definitions (base64-encoded `.kicad_mod` assets) and element positions/rotations
- Injects net names into pads by matching `nets[].pins` terminal UIDs to pad numbers
- Generates a board outline from the bounding box of all placed footprints

### Netlist (`build_netlist`)
- Builds a standard KiCad Orcad netlist from `elements` (components) and `nets` (connections)
- Filters virtual/portal elements (net portals used internally by Flux)

### Schematic (`build_kicad_schematic`)
- Sources terminal inventory from `subDocumentData.elements` (all pins, including those connected only via portals)
- Uses `diagram_position` coordinates to determine left/right pin placement on each symbol body
- Places components in a 5-column fixed grid
- Emits a net label at every pin connection point for all 42 nets

## Notes

- Virtual elements (Flux net portals with labels like `U1 PA7 - J5 3`) are filtered out and do not appear as components
- The schematic layout is auto-generated and not a 1:1 reproduction of the Flux schematic view
- Footprint geometry is taken directly from the `.kicad_mod` asset embedded in the `.flx` file, so pad shapes and copper layers are preserved exactly
