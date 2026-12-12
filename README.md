

# \# AAST Triton ROVs - Ground Control Station (Phase 2)

# 

# Vehicle link (MAVLink \& Admin) over the Phase 1 event bus, hot-reloadable JSON config, and threaded input sampler.

# 

# ```bash

# python -m venv .venv \&\& source .venv/bin/activate

# pip install -e ".\[dev]"

# python -m gcs \[config.json]   # run (default: configs/gcs\_config.json)

# pytest                      # 15 tests

# ruff check .                # lint

# ```

# 

# Edit `configs/gcs\_config.json` while running: mappings reload without a restart. A broken edit is rejected and logged, and the old mapping keeps working.

# 

# \## Layout and dependency rules (R17, R18)

# 

# ```text

# gcs/core        contracts + infrastructure: messages, interfaces, EventBus, ThreadService, logging

# gcs/config      ConfigManager (JSON, profiles), ConfigWatcher (hot reload)

# gcs/input       GamepadDevice, KeyboardDevice, InputMapper (+ dead-zones), InputSampler

# gcs/mavlink     MavlinkService (heartbeat, arm/mode, MANUAL\_CONTROL, telemetry, failsafe)

# gcs/admin       AdminServer (bottomside TCP), AdminClient \& AdminService (GCS)

# gcs/main.py     composition root: the ONLY place that knows every concrete class

# ```

# 

# `config`, `input`, `mavlink`, and `admin` depend on `gcs/core`, never on each other's internals. Modules talk through `MessageBus` topics and the interfaces in `gcs/core/interfaces.py`.

# 

# \## Concurrency (R14, R15)

# 

# | Service | Model | Why |

# | --- | --- | --- |

# | Input polling (done) | thread (`ThreadService`) | I/O-bound, needs low latency |

# | Config watcher (done) | thread (`ThreadService`) | keeps disk I/O away from the sampler |

# | Event bus (done) | one worker thread | decouples publishers from slow subscribers |

# | MAVLink I/O (done) | thread (`ThreadService`) | serial/UDP I/O, rate-limited motion \& failsafe |

# | Admin client/server (done) | thread (`ThreadService`) | dedicated admin socket separate from MAVLink |

# | MNFLTY networking | thread (`ThreadService`) | socket I/O; asyncio may run inside it |

# | Video receive/decode | process (`multiprocessing`, later) | CPU-bound; avoids the GIL |

# | GUI | main thread | most GUI toolkits require it |

# 

# Every service is a `ThreadService` with `start()` / `stop()`. `main.py` starts them in order and stops them in reverse, so adding one is a few lines there. Cross-thread data uses only `queue.Queue`, `threading.Event` and `Lock`. Messages are frozen dataclasses (immutable). A CPU-heavy service such as video decoding can later use `multiprocessing` behind the same bus.

# 

# \## Requirement checklist

# 

# | Req | Where |

# | --- | --- |

# | R1-R5, R8 input, dead-zones \& profiles | `gcs/input/`, `gcs/config/`, `tests/test\_input.py`, `tests/test\_config.py` |

# | R20 MAVLink link \& heartbeat | `gcs/mavlink/service.py` (`MavlinkHeartbeat`, `MavlinkLinkState`) |

# | R21 arm/disarm \& flight modes | `gcs/mavlink/service.py` (`ArmRequest`, `ModeRequest`, `MavlinkCommandAck`) |

# | R22 motion (`MANUAL\_CONTROL`) | `gcs/mavlink/service.py` (`InputFrame` -> steady-rate `MANUAL\_CONTROL`) |

# | R23 telemetry on bus | `gcs/mavlink/service.py` (`MavlinkTelemetry`: depth/alt, armed, mode) |

# | R24 MAVLink failsafe | `gcs/mavlink/service.py` (`FailsafeAlert` + neutral motion on timeout/loss) |

# | R33-R34 admin server, client \& whitelist | `gcs/admin/server.py`, `gcs/admin/client.py`, `tests/test\_phase2.py` |



