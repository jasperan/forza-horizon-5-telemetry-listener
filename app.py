"""Forza Telemetry Platform - entry point."""
import argparse
import logging
from contextlib import asynccontextmanager

import uvicorn

from src.db_writer import create_pool
from src.telemetry_hub import TelemetryHub
from src.coach.engine import CoachEngine
from src.coach.llm_coach import LLMCoach, PRESETS
from src.analytics.car_dna import CarDNACollector
from src.api.routes import create_app


def parse_args():
    p = argparse.ArgumentParser(description="Forza Telemetry Platform")
    p.add_argument("--port", type=int, default=65530, help="UDP listen port (default: 65530)")
    p.add_argument("--web-port", type=int, default=8080, help="HTTP/WS port (default: 8080)")
    p.add_argument("--web-host", default="127.0.0.1",
                   help="HTTP/WS bind host (default: 127.0.0.1; use 0.0.0.0 to expose on the LAN)")
    p.add_argument("--udp-allow", default=None,
                   help="Comma-separated IPs/CIDRs allowed to send telemetry "
                        "(default: accept any sender)")
    p.add_argument("--mode", choices=["race", "always"], default="race",
                   help="'race' = log only during races, 'always' = log everything")
    p.add_argument("--verbose", action="store_true", help="Enable debug logging")
    p.add_argument("--no-db", action="store_true", help="Run without Oracle DB")
    p.add_argument("--enable-llm", action="store_true", help="Enable LLM coaching (Ollama by default)")
    p.add_argument("--llm-preset", choices=sorted(PRESETS), default=None,
                   help="Preconfigured LLM backend for --enable-llm (default: local Ollama)")
    p.add_argument("--llm-url", default=None,
                   help="Override the LLM preset's OpenAI-compatible base URL")
    p.add_argument("--config", default="config.yaml", help="Path to config.yaml")
    args = p.parse_args()
    if args.llm_url and not args.llm_preset:
        p.error("--llm-url requires --llm-preset")
    return args


def main():
    args = parse_args()

    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(asctime)s %(levelname)-8s %(name)s: %(message)s",
    )
    logger = logging.getLogger("forza")

    # DB pool
    db_pool = None
    if not args.no_db:
        db_pool = create_pool(config_path=args.config)
        if db_pool:
            logger.info("Oracle DB connected")
        else:
            logger.warning("Oracle DB unavailable, running in dashboard-only mode")

    # Core hub with all collaborators injected.
    allowed_senders = (
        [part.strip() for part in args.udp_allow.split(",") if part.strip()]
        if args.udp_allow else None
    )

    hub = TelemetryHub(
        udp_port=args.port,
        db_pool=db_pool,
        mode=args.mode,
        allowed_senders=allowed_senders,
        coach_engine=CoachEngine(),
        car_dna=CarDNACollector(),
        llm_coach=LLMCoach(
            enabled=args.enable_llm,
            preset=args.llm_preset,
            base_url=args.llm_url,
        ),
    )

    @asynccontextmanager
    async def lifespan(app):
        hub._udp_transport = await hub.start_udp()
        logger.info("Forza Telemetry Platform running")
        logger.info("  UDP listener: port %d", args.port)
        logger.info("  Dashboard:    http://localhost:%d", args.web_port)
        logger.info("  WebSocket:    ws://localhost:%d/ws/telemetry", args.web_port)
        logger.info("  Mode:         %s", args.mode)
        logger.info("  DB:           %s", "connected" if db_pool else "disabled")
        logger.info("  LLM Coach:    %s", "enabled" if args.enable_llm else "disabled")
        try:
            yield
        finally:
            if hub._udp_transport:
                hub._udp_transport.close()
            # Persist any telemetry still buffered before tearing down the pool.
            hub.db_writer.flush()
            if db_pool:
                db_pool.close()

    # FastAPI app
    app = create_app(hub=hub, db_pool=db_pool, lifespan=lifespan)

    uvicorn.run(app, host=args.web_host, port=args.web_port, log_level="info")


if __name__ == "__main__":
    main()
