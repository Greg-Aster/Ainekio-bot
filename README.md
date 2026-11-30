# Ainekio

Hardware, firmware, control gateway, and 3D browser simulator for **Ainekio**, a 3D-printed quadruped robot companion paired with [Ainekio OS](https://github.com/Greg-Aster/ainekio-os).

[ainek.io](https://ainek.io) · [simulator.ainek.io](https://simulator.ainek.io) · [ainekio-os](https://github.com/Greg-Aster/ainekio-os) · [ainekio-engine](https://github.com/Greg-Aster/ainekio-engine)

| Physical Robot | Browser Simulator |
| :---: | :---: |
| ![Ainekio V2 walking on carpet](docs/images/ainekio-v2-carpet-walk.gif) | ![Ainekio 3D browser simulator](docs/images/simulator-v2-kanzagroth.jpg) |

## Repository Structure

| Path | Description |
| --- | --- |
| `Slave/hardware/` | 3D-printable CAD and STL assemblies (V1, V2, V3) |
| `Slave/firmware/` | ESP32-P4 and ESP32-S3 microcontroller firmware |
| `Slave/software/` | Shared robot protocol, kinematics, and motion models |
| `Master/` | Host gateway, perception, and gait training |
| `apps/simulator/` | Web 3D simulator ([simulator.ainek.io](https://simulator.ainek.io)) |
| `docs/` | Technical specifications, wiring, and setup notes ([index](docs/README.md)) |

## License

Source-available for non-commercial use only:

- **Code, firmware, protocols, models, and datasets**: [PolyForm Noncommercial 1.0.0](LICENSE)
- **3D CAD/STL models and documentation**: [CC BY-NC-SA 4.0](LICENSE-HARDWARE)
- **Attribution and commercial inquiries**: [NOTICE](NOTICE)
