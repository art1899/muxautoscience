# ruff: noqa: N803 - the server calls implementations with the SiLA parameter identifiers as keywords
"""A small SiLA 2 server for the tests of :mod:`labmux.drivers.sila2_bridge`.

Built with ``unitelabs-sila``'s own server API from the feature definitions in
``features/`` (written for these tests; ``CancelController`` is a minimal
rendering of the SiLA core feature of that name).  The server runs in the test
process on 127.0.0.1, on a free port, plaintext or with a self-signed
certificate.  :class:`Instrument` is the "hardware": it records every call and
can be told to misbehave.  :class:`Wire` is a cable between the bridge and the
server that can be cut, stalled or plugged into another server, and
:func:`serve_definition` makes a server send a definition of the test's choosing.

The server is built with the same library as the bridge's client, so it cannot
show a misunderstanding of SiLA that both share; where a test needs a server
that breaks the rules, it switches the library's own checks off first.
"""

from __future__ import annotations

import asyncio
import contextlib
import datetime
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import sila
from sila import server as sila_server

__all__ = [
    "FEATURES",
    "Instrument",
    "RunningServer",
    "Wire",
    "make_certificate",
    "serve_definition",
    "start_server",
]

FEATURES = Path(__file__).parent / "features"
_FACTORIES = {
    "unobservable_command_factory": sila_server.UnobservableCommand,
    "observable_command_factory": sila_server.ObservableCommand,
    "unobservable_property_factory": sila_server.UnobservableProperty,
    "observable_property_factory": sila_server.ObservableProperty,
    "metadata_factory": sila_server.Metadata,
}


@dataclass
class Instrument:
    """State and behaviour behind the test server."""

    speed: int = 0
    lid: str = "Closed"
    samples: int = 0
    #: Seconds one incubation step takes (five steps per incubation).
    step_s: float = 0.01
    #: Calls as ``(command, parameters, metadata)``.
    calls: list[tuple[str, dict[str, Any], dict[str, Any]]] = field(default_factory=list)
    cancel_refuses: bool = False
    #: The cancel controller answers "ok" and cancels nothing.
    cancel_ignored: bool = False
    #: Set while the cancel controller must not answer at all.
    cancel_hangs: asyncio.Event | None = None
    stop_fails: bool = False
    #: Set while an unobservable call must hang (to provoke a timeout).
    hang: asyncio.Event | None = None
    #: What StoreSample returns as its Echo instead of the payload it received.
    echo: bytes | None = None
    #: What StartShaking answers instead of the speed it was given.
    accepted_speed: int | None = None
    #: Chunks of large binaries (SiLA binary transfer) that clients downloaded.
    chunks_served: int = 0
    greeting: str = "stored"


@dataclass
class RunningServer:
    server: Any
    port: int
    instrument: Instrument

    def feature(self, identifier: str) -> Any:
        """The server-side feature object, to bend it for a test."""
        return next(f for f in self.server.features.values() if f.identifier == identifier)

    def running(self) -> list[str]:
        """Status names of the server's observable command executions."""
        return [execution.status.name for execution in self.server.command_executions.values()]

    async def close(self) -> None:
        await self.server.stop()


def make_certificate(address: str = "127.0.0.1") -> tuple[bytes, bytes]:
    """A self-signed server certificate for ``address``: ``(certificate PEM, key PEM)``."""
    cert = sila.create_certificate("8e7c4f2a-0b1d-4c3e-9f5a-6d2b1a0c9e8f", ip_addresses=[address])
    return cert.pem_certificate, cert.pem_private_key


def serve_definition(running: RunningServer, feature: str, text: str) -> None:
    """Make the server answer GetFeatureDefinition for the feature named ``feature`` with ``text``, unchecked.

    The library's server would not send a definition that breaks the standard's
    schema; a hostile or broken server would.
    """
    command = running.feature("SiLAService").commands["GetFeatureDefinition"]
    command.responses["FeatureDefinition"].data_type = sila.String
    genuine = command.function

    async def get_feature_definition(feature_identifier: str, *, metadata: Any) -> dict[str, str]:
        if f"/{feature}/" in feature_identifier:
            return {"FeatureDefinition": text}
        answer: dict[str, str] = await genuine(feature_identifier, metadata=metadata)
        return answer

    command.function = get_feature_definition


class Wire:
    """A TCP cable from a local port to a server's port: it can be cut, stalled and re-plugged."""

    def __init__(self, target_port: int) -> None:
        #: Where new connections lead; change it to "plug the cable into another server".
        self.target_port = target_port
        self.port = 0
        #: Cleared while nothing passes in either direction, and nobody is told (a pulled cable).
        self.flowing = asyncio.Event()
        self.flowing.set()
        #: Cleared while requests still reach the server but none of its answers comes back.
        self.answering = asyncio.Event()
        self.answering.set()
        self._server: asyncio.Server | None = None
        self._writers: list[asyncio.StreamWriter] = []
        self._pumps: set[asyncio.Task[None]] = set()

    async def start(self) -> Wire:
        self._server = await asyncio.start_server(self._accept, "127.0.0.1", 0)
        self.port = int(self._server.sockets[0].getsockname()[1])
        return self

    async def _accept(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            far_reader, far_writer = await asyncio.open_connection("127.0.0.1", self.target_port)
        except OSError:
            writer.close()
            return
        self._writers += [writer, far_writer]
        for source, sink, answers in ((reader, far_writer, False), (far_reader, writer, True)):
            pump = asyncio.ensure_future(self._pump(source, sink, answers))
            self._pumps.add(pump)
            pump.add_done_callback(self._pumps.discard)

    async def _pump(self, source: asyncio.StreamReader, sink: asyncio.StreamWriter, answers: bool) -> None:
        with contextlib.suppress(OSError):
            while data := await source.read(65536):
                await self.flowing.wait()
                if answers:
                    await self.answering.wait()
                sink.write(data)
                await sink.drain()
        with contextlib.suppress(OSError):
            sink.close()

    def cut(self) -> None:
        """Break every open connection; the port stays, so the client can connect again."""
        writers, self._writers = self._writers, []
        for writer in writers:
            writer.transport.abort()

    async def close(self) -> None:
        self.cut()
        if self._server is not None:
            self._server.close()
        for pump in list(self._pumps):
            pump.cancel()
        await asyncio.gather(*self._pumps, return_exceptions=True)


def _metadata_dict(metadata: dict[Any, Any]) -> dict[str, Any]:
    return {str(key).rpartition("/")[2]: value for key, value in metadata.items()}


async def start_server(
    instrument: Instrument | None = None,
    *,
    features: list[str] | None = None,
    replace: dict[str, str] | None = None,
    tls: tuple[bytes, bytes] | None = None,
    uuid: str | None = None,
) -> RunningServer:
    """Start a server with the given feature files (default: all), optionally rewritten.

    :param replace: ``{file name: XML}`` to serve instead of a file's content.
    :param tls: ``(certificate, key)`` to serve with TLS.
    :param uuid: the server's UUID (default: a new one), to play "the same instrument, restarted".
    """
    instrument = instrument or Instrument()
    names = features or sorted(p.name for p in FEATURES.glob("*.sila.xml"))
    config = sila_server.ServerConfig(hostname="127.0.0.1", port=0, name="Test Server", type="TestServer")
    if uuid is not None:
        config.uuid = uuid
    if tls is not None:
        config.tls = True
        config.certificate_chain, config.private_key = tls
    server = sila_server.Server(config)
    feats = {}
    for name in names:
        text = (replace or {}).get(name) or (FEATURES / name).read_text()
        feat = sila.Feature.from_definition(text, dict(_FACTORIES))
        feats[feat.identifier] = feat
        server.register_feature(feat)
    _implement(feats, instrument, server)
    transfer = server.binary_transfer_handler
    serve_chunk = transfer.download_chunk

    async def download_chunk(request: Any) -> Any:
        instrument.chunks_served += 1
        return await serve_chunk(request)

    transfer.download_chunk = download_chunk
    await server.start()
    return RunningServer(server, int(server._address.rpartition(":")[2]), instrument)


def _implement(feats: dict[str, Any], hw: Instrument, server: Any) -> None:
    if "ShakerController" in feats:
        shaker = feats["ShakerController"]

        async def start_shaking(Speed: int, metadata: Any) -> dict[str, Any]:
            hw.calls.append(("StartShaking", {"Speed": Speed}, _metadata_dict(metadata)))
            if hw.hang is not None:
                await hw.hang.wait()
            if hw.lid == "Open":
                raise shaker.errors["LidOpen"]("the lid is open \x1b[31m\x07 close it")
            hw.speed = Speed
            return {"AcceptedSpeed": Speed if hw.accepted_speed is None else hw.accepted_speed}

        def stop_shaking(metadata: Any) -> dict[str, Any]:
            hw.calls.append(("StopShaking", {}, _metadata_dict(metadata)))
            if hw.stop_fails:
                raise RuntimeError("motor controller does not answer")
            hw.speed = 0
            return {}

        shaker.commands["StartShaking"].function = start_shaking
        shaker.commands["StopShaking"].function = stop_shaking
        shaker.properties["CurrentSpeed"].function = lambda metadata: {"CurrentSpeed": hw.speed}

        async def lid_state(metadata: Any) -> Any:
            yield {"LidState": hw.lid}

        shaker.properties["LidState"].function = lid_state

    if "IncubationService" in feats:
        incubation = feats["IncubationService"]

        async def incubate(
            Duration: float, Label: str, metadata: Any, command_execution: Any
        ) -> dict[str, Any]:
            hw.calls.append(("Incubate", {"Duration": Duration, "Label": Label}, _metadata_dict(metadata)))
            if Duration > 1000:
                raise incubation.errors["TooLong"]("at most 1000 s, please")
            for step in range(1, 6):
                await asyncio.sleep(hw.step_s)
                command_execution.update_execution_info(progress=step / 5)
                command_execution.send_intermediate_responses({"Elapsed": Duration * step / 5})
            return {"Report": f"incubated {Label}\n\x1b[2Jdone"}

        incubation.commands["Incubate"].function = incubate

    if "SampleStore" in feats:
        store = feats["SampleStore"]
        badge = store.metadata["OperatorBadge"]
        badge.affects = [str(store.commands["StoreSample"].fully_qualified_identifier)]
        badge.function = staticmethod(lambda value, context: None)

        def store_sample(Sample: Any, Tags: list[str], Payload: bytes, metadata: Any) -> dict[str, Any]:
            hw.calls.append(
                (
                    "StoreSample",
                    {"Sample": Sample, "Tags": Tags, "Payload": Payload},
                    _metadata_dict(metadata),
                )
            )
            if Sample["SampleId"] == "XX0000":  # a server that echoes the caller's credentials in an error
                raise RuntimeError(
                    f"badge {_metadata_dict(metadata).get('OperatorBadge')} may not store XX0000"
                )
            hw.samples += 1
            return {
                "Stored": Sample,
                "StoredAt": datetime.datetime(2026, 12, 6, 8, 30, tzinfo=datetime.UTC),
                "Echo": Payload if hw.echo is None else hw.echo,
            }

        store.commands["StoreSample"].function = store_sample
        store.properties["SampleCount"].function = lambda metadata: {"SampleCount": hw.samples}

    if "CancelController" in feats:
        cancel = feats["CancelController"]

        async def cancel_command(CommandExecutionUUID: str, metadata: Any) -> dict[str, Any]:
            hw.calls.append(
                ("CancelCommand", {"CommandExecutionUUID": CommandExecutionUUID}, _metadata_dict(metadata))
            )
            if hw.cancel_hangs is not None:
                await hw.cancel_hangs.wait()
            if hw.cancel_refuses:
                raise cancel.errors["OperationNotSupported"]("not now")
            if hw.cancel_ignored:
                return {}
            execution = server.command_executions.get(CommandExecutionUUID)
            if execution is None:
                raise cancel.errors["InvalidCommandExecutionUUID"]("unknown execution")
            execution.cancel()
            return {}

        async def cancel_all(metadata: Any) -> dict[str, Any]:
            hw.calls.append(("CancelAll", {}, _metadata_dict(metadata)))
            if hw.cancel_hangs is not None:
                await hw.cancel_hangs.wait()
            if hw.cancel_refuses:
                raise cancel.errors["OperationNotSupported"]("not now")
            if hw.cancel_ignored:
                return {}
            for execution in list(server.command_executions.values()):
                execution.cancel()
            return {}

        cancel.commands["CancelCommand"].function = cancel_command
        cancel.commands["CancelAll"].function = cancel_all
