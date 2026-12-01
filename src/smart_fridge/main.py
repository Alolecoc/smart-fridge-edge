import argparse
import json
import logging
import queue
import signal
import sys
import tempfile
import threading
import time
from dataclasses import asdict, replace
from datetime import UTC, datetime
from pathlib import Path
from uuid import uuid4

from smart_fridge.config import AppConfig, load_config
from smart_fridge.events import EventProcessor
from smart_fridge.hardware.interfaces import DoorSensor, ThermalNode, VideoRecorder
from smart_fridge.hardware.simulated import (
    SimulatedDoorSensor,
    SimulatedLighting,
    SimulatedRecorder,
)
from smart_fridge.logging_setup import configure_logging
from smart_fridge.orchestrator import DebouncedDoor, EventResult, Orchestrator, Recording
from smart_fridge.segmentation import find_segments, motion_samples, video_duration
from smart_fridge.service import MLService


def main() -> None:
    parser = argparse.ArgumentParser(description="Smart fridge edge orchestrator.")
    parser.add_argument(
        "--config", type=Path, default=Path(__file__).resolve().parents[2] / "config/default.toml"
    )
    action = parser.add_mutually_exclusive_group()
    action.add_argument(
        "--run",
        action="store_true",
        help="Live system: record while the door is open, segment, queue and run ML.",
    )
    action.add_argument(
        "--serve", action="store_true", help="Only process queued segments and run cleanup."
    )
    action.add_argument(
        "--submit", type=Path, help="Segment and queue an existing clip, as after a door event."
    )
    action.add_argument("--capture-id", help="Process this existing pending capture once.")
    action.add_argument(
        "--export-acquisition", type=Path, help="Export saved acquisition results for review."
    )
    action.add_argument(
        "--clear",
        choices=("production", "acquisition", "test"),
        help="Delete all managed videos and database records for one mode.",
    )
    action.add_argument(
        "--check-door", action="store_true", help="Print the door switch level live."
    )
    action.add_argument(
        "--check-cameras", action="store_true", help="Record 3 s from every camera."
    )
    action.add_argument(
        "--check-thermal", action="store_true", help="Connect to the ESP and print its status."
    )
    action.add_argument(
        "--thermal-live", action="store_true", help="Show live thermal frames in a browser."
    )
    action.add_argument(
        "--analyse-motion", type=Path, help="Print motion levels and segments of a clip."
    )
    action.add_argument(
        "--capture-image", type=Path, help="Acquisition: save one still photo from --camera."
    )
    action.add_argument(
        "--capture-burst", type=Path, help="Acquisition: save a rapid series into a directory."
    )
    action.add_argument(
        "--event-status", nargs="?", const="latest", help="Show latest or specified capture state."
    )
    action.add_argument(
        "--retry", nargs="?", const="latest", help="Retry latest or specified failed capture."
    )
    action.add_argument(
        "--show-config", action="store_true", help="Print validated effective config."
    )
    parser.add_argument("--event-id", help="Door event for --submit.")
    parser.add_argument("--camera", help="Camera name for --submit (fridge or door).")
    parser.add_argument("--pin", type=int, help="BCM GPIO pin for --check-door.")
    parser.add_argument("--seconds", type=float, default=60.0, help="Duration of --check-door.")
    parser.add_argument("--host", default="127.0.0.1", help="Bind address for --thermal-live.")
    parser.add_argument("--port", type=int, default=9001, help="Port for --thermal-live.")
    parser.add_argument("--burst-count", type=int, default=60)
    parser.add_argument("--burst-interval", type=float, default=1.0)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument(
        "--data-aquisition", "--data-acquisition", dest="acquisition", action="store_true"
    )
    mode.add_argument("--production", action="store_true")
    mode.add_argument(
        "--test",
        action="store_true",
        help="Production, and every clip and prediction is also shown in the review tool.",
    )
    arguments = parser.parse_args()
    config = load_config(arguments.config)
    if arguments.acquisition or arguments.production or arguments.test:
        selected = (
            "acquisition" if arguments.acquisition else "test" if arguments.test else "production"
        )
        config = replace(config, ml=replace(config.ml, mode=selected))
    configure_logging(config.log_level)

    if arguments.show_config:
        print(json.dumps(asdict(config), indent=2, default=str))
        return

    if arguments.check_door:
        check_door(config, arguments.pin, arguments.seconds)
        return
    if arguments.check_cameras:
        check_cameras(config)
        return
    if arguments.check_thermal:
        check_thermal(config)
        return
    if arguments.thermal_live:
        from smart_fridge.thermal_live import run_thermal_live

        run_thermal_live(config.thermal, arguments.host, arguments.port)
        return
    if arguments.analyse_motion:
        analyse_motion(config, arguments.analyse_motion)
        return
    if arguments.capture_image:
        if config.ml.mode != "acquisition":
            parser.error("--capture-image needs --data-acquisition")
        capture_image(config, arguments.capture_image, arguments.camera)
        return
    if arguments.capture_burst:
        if config.ml.mode != "acquisition":
            parser.error("--capture-burst needs --data-acquisition")
        if arguments.burst_count < 1 or arguments.burst_count > 500:
            parser.error("--burst-count must be between 1 and 500")
        if arguments.burst_interval < 0.5:
            parser.error("--burst-interval must be at least 0.5 seconds")
        capture_burst_images(
            config,
            arguments.capture_burst,
            arguments.camera,
            arguments.burst_count,
            arguments.burst_interval,
        )
        return

    service = MLService(config.ml)
    if arguments.event_status:
        capture_id = None if arguments.event_status == "latest" else arguments.event_status
        status = service.database.capture_status(capture_id)
        if status is None:
            raise SystemExit("no matching capture")
        print(json.dumps(status, indent=2, default=str))
        return
    if arguments.retry:
        capture_id = None if arguments.retry == "latest" else arguments.retry
        try:
            queued = service.database.retry(capture_id)
        except ValueError as error:
            raise SystemExit(str(error)) from error
        print(f"capture {queued} state FAILED -> PENDING")
        return
    if arguments.clear:
        captures, recordings = service.database.clear(arguments.clear)
        print(f"cleared {captures} captures and {recordings} recordings")
        return
    if arguments.export_acquisition:
        service.database.export_acquisition(arguments.export_acquisition)
        return
    if arguments.submit:
        if not arguments.camera:
            parser.error("--submit requires --camera")
        submit(config, service, arguments.submit, arguments.camera, arguments.event_id)
        return
    if arguments.run:
        if not config.ml.enabled:
            parser.error("--run needs [ml] enabled, for example --config config/pi.toml")
        run_live(config, service)
        return
    if arguments.serve or arguments.capture_id:
        if not config.ml.enabled:
            parser.error("enable [ml] or use --config config/ml.toml")
        service.start()
        signal.signal(signal.SIGTERM, lambda *_: service.stop_event.set())
        try:
            if arguments.capture_id:
                if not service.worker.process_one(arguments.capture_id):
                    parser.error("capture is not pending or does not exist")
                service.maintain()
                with service.database.connect() as connection:
                    status = connection.execute(
                        "SELECT status FROM captures WHERE capture_id = ?",
                        (arguments.capture_id,),
                    ).fetchone()[0]
                if status != "completed":
                    raise SystemExit(1)
            else:
                service.process_queue()
        except KeyboardInterrupt:
            pass
        finally:
            service.stop()
        return
    simulate_one_event(config)


def make_hardware(config: AppConfig) -> tuple[DoorSensor, list[VideoRecorder]]:
    """Real GPIO door and cameras on the Pi, or simulated ones for development."""
    if config.simulated_hardware:
        return SimulatedDoorSensor(), [SimulatedRecorder(name=c.name) for c in config.cameras]
    from smart_fridge.hardware.raspberry_pi import GpioDoorSensor, ProcessRecorder

    return GpioDoorSensor(config.door), [ProcessRecorder(camera) for camera in config.cameras]


def make_thermal(config: AppConfig) -> ThermalNode | None:
    """Create the optional ESP thermal transport only when configured."""
    if not config.thermal.enabled:
        return None
    from smart_fridge.hardware.thermal_serial import SerialThermalNode

    return SerialThermalNode(config.thermal)


def run_live(
    config: AppConfig,
    service: MLService,
    hardware: tuple[DoorSensor, list[VideoRecorder]] | None = None,
    stop: threading.Event | None = None,
) -> None:
    """Door loop in the main thread; segmentation and ML run in background threads."""
    logger = logging.getLogger("smart_fridge.live")
    if hardware is None:
        if config.simulated_hardware:
            raise SystemExit("--run needs real hardware: set simulated_hardware = false")
        hardware = make_hardware(config)
    raw_door, recorders = hardware
    # Acquisition is an intentional manual still-image mode. It does not consume
    # the thermal serial port or react to the door switch in the background.
    acquisition = config.ml.mode == "acquisition"
    try:
        thermal = None if acquisition else make_thermal(config)
    except Exception:
        thermal = None
        logger.exception("thermal node unavailable; RGB-only operation continues")
    door = DebouncedDoor(raw_door, config.door.debounce_seconds)
    system = Orchestrator(
        door,
        SimulatedLighting(),  # No controllable lighting is installed yet.
        recorders,
        config.ml.database_directory / "staging",
        thermal=thermal,
        wait_after_close_seconds=config.wait_after_close_seconds,
        max_recording_seconds=config.segmentation.max_recording_seconds,
    )
    processor = EventProcessor(service.database, config.segmentation, config.ml.mode)
    events: queue.Queue[EventResult | None] = queue.Queue()

    def process_events() -> None:
        while (event := events.get()) is not None:
            try:
                processor.process(event)
            except Exception:
                logger.exception("event %s could not be processed", event.event_id)

    service.start()
    segmentation = threading.Thread(target=process_events, name="segmentation", daemon=True)
    ml_queue = threading.Thread(target=service.process_queue, name="ml-queue", daemon=True)
    segmentation.start()
    ml_queue.start()
    if stop is None:
        stop = threading.Event()
        signal.signal(signal.SIGTERM, lambda *_: stop.set() if stop else None)
    logger.info(
        "live in %s mode with cameras %s; %s",
        config.ml.mode,
        ", ".join(recorder.name for recorder in recorders),
        "door recording is off" if acquisition else "waiting for the door",
    )
    try:
        while not stop.is_set():
            try:
                result = None if acquisition else system.poll()
                if result is not None:
                    events.put(result)
            except Exception:
                logger.exception("door event failed; waiting for the door to close")
                system.reset()
            stop.wait(config.door.poll_interval_seconds)
    except KeyboardInterrupt:
        pass
    finally:
        # Close files cleanly if the service stops with the door open.
        if system.active:
            events.put(system.finish("service stopped"))
        events.put(None)
        segmentation.join()
        service.stop_event.set()
        ml_queue.join()
        service.stop()
        if thermal is not None:
            thermal.close()


def submit(
    config: AppConfig, service: MLService, clip: Path, camera: str, event_id: str | None
) -> None:
    """Treat an existing clip as one camera's recording of a door event."""
    if camera not in {c.name for c in config.cameras}:
        raise SystemExit(f"--camera must be one of {[c.name for c in config.cameras]}")
    opened = datetime.now(UTC)
    event_id = event_id or f"{opened:%Y%m%dT%H%M%SZ}-submitted"
    staging = config.ml.database_directory / "staging" / f"{event_id}-submit"
    staging.mkdir(parents=True, exist_ok=False)
    metadata = staging / "metadata.json"
    metadata.write_text(
        f'{{"event_id": "{event_id}", "door_opened_at": "{opened.isoformat()}", '
        f'"submitted_file": "{clip.name}"}}\n',
        encoding="utf-8",
    )
    event = EventResult(
        event_id=event_id,
        event_directory=staging,
        metadata_path=metadata,
        door_opened_at=opened,
        door_closed_at=opened,
        recordings=(Recording(camera, clip.resolve(), opened),),
    )
    processor = EventProcessor(service.database, config.segmentation, config.ml.mode)
    for capture_id in processor.process(event, keep_sources=True):
        print(capture_id)


def check_door(config: AppConfig, pin: int | None, seconds: float) -> None:
    """Show the raw level so the pin and open_level can be set correctly."""
    from smart_fridge.hardware.raspberry_pi import GpioDoorSensor

    door_config = replace(config.door, gpio_pin=pin if pin is not None else config.door.gpio_pin)
    sensor = GpioDoorSensor(door_config)
    print(
        f"GPIO{door_config.gpio_pin}, pull_up={door_config.pull_up}. "
        f"Open and close the door; open_level is currently '{door_config.open_level}'."
    )
    last = ""
    deadline = time.monotonic() + seconds
    try:
        while time.monotonic() < deadline:
            level = sensor.level()
            if level != last:
                state = "OPEN" if level == door_config.open_level else "closed"
                print(f"{datetime.now():%H:%M:%S.%f}"[:-3], f"level={level} -> door {state}")
                last = level
            time.sleep(0.02)
    except KeyboardInterrupt:
        pass
    finally:
        sensor.close()


def check_cameras(config: AppConfig) -> None:
    """Record a short clip from each camera and report what was saved."""
    _, recorders = make_hardware(config)
    folder = config.ml.database_directory / "camera-check"
    folder.mkdir(parents=True, exist_ok=True)
    failures = 0
    for recorder in recorders:
        try:
            recorder.start(folder / f"{recorder.name}.mp4")
            time.sleep(3)
            path = recorder.stop()
            print(f"{recorder.name}: OK, {video_duration(path):.1f} s saved to {path}")
        except Exception as error:
            failures += 1
            print(f"{recorder.name}: FAILED - {error}")
    if failures:
        raise SystemExit(1)


def check_thermal(config: AppConfig) -> None:
    """Verify that the ESP serial protocol responds without starting a door event."""
    if not config.thermal.enabled:
        raise SystemExit("thermal is disabled in the selected configuration")
    thermal = make_thermal(config)
    assert thermal is not None
    try:
        print(json.dumps(thermal.status(), indent=2))
    finally:
        thermal.close()


def capture_image(config: AppConfig, destination: Path, camera_name: str | None) -> None:
    """Take one RGB photo and synchronized frames from every thermal camera."""
    destination.parent.mkdir(parents=True, exist_ok=True)
    cameras = {camera.name: camera for camera in config.cameras}
    camera = cameras.get(camera_name or config.cameras[0].name)
    if camera is None:
        raise SystemExit(f"--camera must be one of {list(cameras)}")
    from smart_fridge.hardware.raspberry_pi import capture_still

    captured_at = datetime.now(UTC)
    # Keep the complete SF1 start command below the ESP USB console's 128-byte
    # receive boundary. Acquisition is already recorded separately as `mode`.
    event_id = f"{captured_at:%Y%m%dT%H%M%SZ}-{uuid4().hex[:8]}"
    thermal_paths: list[Path] = []
    if config.thermal.enabled:
        try:
            thermal_paths = capture_thermal_frames(config, destination, event_id)
            for path in thermal_paths:
                print(path)
        except Exception as error:
            print(f"thermal: {error}", file=sys.stderr)
    print(capture_still(camera, destination))
    metadata = {
        "event_id": event_id,
        "mode": "acquisition",
        "captured_at": captured_at.isoformat(),
        "rgb_camera": camera.name,
        "rgb_file": destination.name,
        "thermal_cameras": [
            path.stem.removeprefix(destination.stem + ".") for path in thermal_paths
        ],
        "thermal_files": [path.name for path in thermal_paths],
    }
    metadata_path = destination.with_suffix(".metadata.json")
    metadata_path.write_text(
        json.dumps(metadata, indent=2, sort_keys=True) + "\n", encoding="utf-8"
    )
    print(metadata_path)


def capture_thermal_frames(config: AppConfig, destination: Path, event_id: str) -> list[Path]:
    """Save a stable frame from each available camera in one short capture."""
    from smart_fridge.hardware.thermal_serial import SerialThermalNode

    node = SerialThermalNode(config.thermal)
    frames: dict[str, dict[str, object]] = {}
    try:
        node.status()
        expected = node.available_camera_ids()
        if not expected:
            raise RuntimeError("ESP reports no available thermal cameras")
        # Give the USB serial link one quiet interval after the status probe.
        # Starting immediately can lose the start acknowledgement when the
        # dual-camera node begins emitting its larger frame stream.
        time.sleep(1.0)
        with tempfile.TemporaryDirectory(prefix="smart-fridge-photo-") as directory:
            capture_directory = Path(directory)
            node.start(event_id, capture_directory)
            try:
                # The MLX90640 updates its two chessboard subpages alternately; the
                # first two frames after start mix stale and new halves.
                deadline = time.monotonic() + 5.0
                while time.monotonic() < deadline:
                    counts = node.frame_counts()
                    if all(counts.get(camera, 0) >= 3 for camera in expected):
                        break
                    time.sleep(0.05)
            finally:
                try:
                    node.stop(event_id)
                except Exception:
                    logging.getLogger(__name__).exception("thermal stop failed after photo")
            frames = node.latest_frames()
    finally:
        node.close()
    if not frames:
        raise RuntimeError("no thermal frames within 5 s")
    paths: list[Path] = []
    for camera, frame in sorted(frames.items()):
        path = destination.with_suffix(f".{camera}.json")
        path.write_text(json.dumps(frame, separators=(",", ":")) + "\n", encoding="utf-8")
        paths.append(path)
    return paths


def capture_burst_images(
    config: AppConfig,
    destination: Path,
    camera_name: str | None,
    count: int,
    interval_seconds: float,
) -> None:
    """Keep thermal capture alive while taking a rapid sequence of RGB stills."""
    from smart_fridge.hardware.raspberry_pi import capture_still
    from smart_fridge.hardware.thermal_serial import SerialThermalNode

    destination.mkdir(parents=True, exist_ok=True)
    cameras = {camera.name: camera for camera in config.cameras}
    camera = cameras.get(camera_name or config.cameras[0].name)
    if camera is None:
        raise SystemExit(f"--camera must be one of {list(cameras)}")

    started_at = datetime.now(UTC)
    burst_id = f"{started_at:%Y%m%dT%H%M%SZ}-{uuid4().hex[:8]}"
    node = SerialThermalNode(config.thermal) if config.thermal.enabled else None
    thermal_directory: tempfile.TemporaryDirectory[str] | None = None
    try:
        if node is not None:
            node.status()
            if not node.available_camera_ids():
                raise RuntimeError("ESP reports no available thermal cameras")
            time.sleep(1.0)
            thermal_directory = tempfile.TemporaryDirectory(prefix="smart-fridge-burst-")
            node.start(burst_id, Path(thermal_directory.name))
            deadline = time.monotonic() + 5.0
            while time.monotonic() < deadline:
                expected = node.available_camera_ids()
                counts = node.frame_counts()
                if expected and all(counts.get(name, 0) >= 3 for name in expected):
                    break
                time.sleep(0.05)

        next_capture = time.monotonic()
        for index in range(1, count + 1):
            time.sleep(max(0.0, next_capture - time.monotonic()))
            captured_at = datetime.now(UTC)
            photo = destination / f"photo-{index:04d}.jpg"
            capture_still(camera, photo, immediate=True)
            event_id = f"{burst_id}-{index:04d}"
            thermal_paths: list[Path] = []
            if node is not None:
                for thermal_camera, frame in sorted(node.latest_frames().items()):
                    frame["event_id"] = event_id
                    path = photo.with_suffix(f".{thermal_camera}.json")
                    path.write_text(
                        json.dumps(frame, separators=(",", ":")) + "\n",
                        encoding="utf-8",
                    )
                    thermal_paths.append(path)
            metadata = {
                "event_id": event_id,
                "burst_id": burst_id,
                "burst_index": index,
                "mode": "acquisition",
                "captured_at": captured_at.isoformat(),
                "rgb_camera": camera.name,
                "rgb_file": photo.name,
                "thermal_cameras": [
                    path.stem.removeprefix(photo.stem + ".") for path in thermal_paths
                ],
                "thermal_files": [path.name for path in thermal_paths],
            }
            photo.with_suffix(".metadata.json").write_text(
                json.dumps(metadata, indent=2, sort_keys=True) + "\n",
                encoding="utf-8",
            )
            print(f"BURST_IMAGE {photo}", flush=True)
            next_capture += interval_seconds
    finally:
        if node is not None:
            if node.active_event == burst_id:
                try:
                    node.stop(burst_id)
                except Exception:
                    logging.getLogger(__name__).exception("thermal stop failed after burst")
            node.close()
        if thermal_directory is not None:
            thermal_directory.cleanup()


def analyse_motion(config: AppConfig, clip: Path) -> None:
    """Help choose [segmentation] motion_threshold from a real recording."""
    settings = config.segmentation
    samples = motion_samples(clip, settings.analysis_fps)
    duration = video_duration(clip)
    for time_point, value in samples:
        bar = "#" * min(60, int(value * 4))
        marker = " <" if value >= settings.motion_threshold else ""
        print(f"{time_point:7.2f} s {value:7.2f} {bar}{marker}")
    print(
        f"threshold {settings.motion_threshold}: segments",
        find_segments(samples, duration, settings),
    )


def simulate_one_event(config: AppConfig) -> None:
    """Development demo without hardware: one door event with placeholder recordings."""
    door = SimulatedDoorSensor()
    recorders = [SimulatedRecorder(name=camera.name) for camera in config.cameras]
    system = Orchestrator(door, SimulatedLighting(), recorders, config.data_directory)
    print("Simulating one door event...")
    door.open = True
    system.poll()
    door.open = False
    result = system.poll()
    if result is not None:
        print(f"Recorded event {result.event_id} in {result.event_directory}")
        print("Use --submit clip.mp4 --camera fridge to run a real clip through the ML chain.")


if __name__ == "__main__":
    main()
