"""
Hybrid Vericore miner: search discovery + fetch + extract + verify.
Uses pipeline from vericore_miner_strategy.md; output conforms to MINER_OUTPUT_SCHEMA.md.
"""
import os
import time
import argparse
import traceback
import asyncio
import logging
import threading
from typing import Tuple, Set, Optional

import bittensor as bt
from dotenv import load_dotenv

from shared.log_data import LoggerType
from shared.proxy_log_handler import register_proxy_log_handler
from shared.veridex_protocol import VericoreSynapse, SourceEvidence

from miner.hybrid.pipeline import run_pipeline_async

load_dotenv()


def _run_async_from_sync(coro):
    """Run a coroutine from synchronous code without assuming we own the event loop.
    Bittensor axon may call our forward from an already-running loop, so asyncio.run()
    would raise. Run the coroutine in a dedicated thread with its own loop instead.
    """
    result = [None]
    exception = [None]

    def run():
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        try:
            result[0] = loop.run_until_complete(coro)
        except Exception as e:
            exception[0] = e
        finally:
            loop.close()

    thread = threading.Thread(target=run)
    thread.start()
    thread.join()
    if exception[0] is not None:
        raise exception[0]
    return result[0]

# bt.logging.set_trace()  # uncomment for verbose trace


class Miner:
    def __init__(self):
        self.config = self.get_config()
        self.setup_bittensor_objects()
        self.setup_logging()

        # Optional: comma-separated list of blacklisted domains (e.g. from .env)
        self._blacklisted_domains: Optional[Set[str]] = self._load_blacklisted_domains()
        if self._blacklisted_domains:
            bt.logging.info(f"Miner blacklist: {len(self._blacklisted_domains)} domains")

    def _load_blacklisted_domains(self) -> Optional[Set[str]]:
        raw = os.environ.get("MINER_BLACKLISTED_DOMAINS", "").strip()
        if not raw:
            return None
        return {d.strip().lower() for d in raw.split(",") if d.strip()}

    def get_config(self):
        parser = argparse.ArgumentParser()
        parser.add_argument("--custom", default="my_custom_value", help="Adds a custom value.")
        parser.add_argument("--netuid", type=int, default=70, help="Subnet UID (Vericore=70).")
        bt.subtensor.add_args(parser)
        bt.logging.add_args(parser)
        bt.wallet.add_args(parser)
        bt.axon.add_args(parser)

        config = bt.config(parser)
        config.full_path = os.path.expanduser(
            "{}/{}/{}/netuid{}/{}".format(
                config.logging.logging_dir,
                config.wallet.name,
                config.wallet.hotkey_str,
                config.netuid,
                "miner",
            )
        )
        os.makedirs(config.full_path, exist_ok=True)
        return config

    def setup_logging(self):
        bt.logging(config=self.config, logging_dir=self.config.full_path)
        bt.logging.info(
            f"Running hybrid miner for subnet: {self.config.netuid} on network: {self.config.subtensor.network}"
        )
        bt.logging.info(self.config)

    def setup_proxy_logger(self):
        bt_logger = logging.getLogger("bittensor")
        register_proxy_log_handler(bt_logger, LoggerType.Miner, self.wallet)

    def setup_bittensor_objects(self):
        bt.logging.info("Setting up Bittensor objects.")
        self.wallet = bt.wallet(config=self.config)
        bt.logging.info(f"Wallet: {self.wallet}")

        self.subtensor = bt.subtensor(config=self.config)
        bt.logging.info(f"Subtensor: {self.subtensor}")

        self.metagraph = self.subtensor.metagraph(self.config.netuid)
        bt.logging.info(f"Metagraph: {self.metagraph}")

        if self.wallet.hotkey.ss58_address not in self.metagraph.hotkeys:
            bt.logging.error(
                f"\nYour miner: {self.wallet} is not registered.\nRun 'btcli register' and try again."
            )
            exit()
        else:
            self.my_subnet_uid = self.metagraph.hotkeys.index(self.wallet.hotkey.ss58_address)
            bt.logging.info(f"Miner on uid: {self.my_subnet_uid}")

    def blacklist_fn(self, synapse: VericoreSynapse) -> Tuple[bool, str]:
        if synapse.dendrite.hotkey not in self.metagraph.hotkeys:
            bt.logging.trace(f"Blacklisting unrecognized hotkey {synapse.dendrite.hotkey}")
            return True, None

        try:
            neuron_uid = self.metagraph.hotkeys.index(synapse.dendrite.hotkey)
            neuron = self.metagraph.neurons[neuron_uid]

            if not neuron.validator_permit:
                bt.logging.warning(
                    f"Blacklisting non-validator hotkey {synapse.dendrite.hotkey} (uid: {neuron_uid})"
                )
                return True, None

            if neuron.axon_info is None:
                bt.logging.warning(
                    f"Blacklisting validator {synapse.dendrite.hotkey} (uid: {neuron_uid}): no axon_info"
                )
                return True, None
            if not neuron.axon_info.is_serving:
                bt.logging.warning(
                    f"Blacklisting validator {synapse.dendrite.hotkey} (uid: {neuron_uid}): axon not serving"
                )
                return True, None

            bt.logging.trace(
                f"Accepting request from validator hotkey {synapse.dendrite.hotkey} (uid: {neuron_uid})"
            )
            return False, None
        except (ValueError, IndexError) as e:
            bt.logging.error(
                f"Error validating hotkey {synapse.dendrite.hotkey}: {e}. Blacklisting for safety."
            )
            return True, None

    def veridex_forward(self, synapse: VericoreSynapse) -> VericoreSynapse:
        """
        Run hybrid pipeline (search → fetch → extract → verify) and set veridex_response.
        Returns up to 5 SourceEvidence items; empty list if no evidence found.
        """
        request_id = getattr(synapse, "request_id", "") or ""
        statement = synapse.statement
        preferred_sources = getattr(synapse, "sources", []) or []

        bt.logging.info(f"{request_id} | Received Veridex request (hybrid)")
        if not statement or not statement.strip():
            synapse.veridex_response = []
            return synapse

        try:
            evidence = _run_async_from_sync(
                run_pipeline_async(
                    statement=statement.strip(),
                    request_id=request_id,
                    preferred_sources=preferred_sources,
                    blacklisted_domains=self._blacklisted_domains,
                )
            )
        except Exception as e:
            bt.logging.error(f"{request_id} | Hybrid pipeline error: {e}\n{traceback.format_exc()}")
            evidence = []

        synapse.veridex_response = evidence if evidence else []
        bt.logging.info(
            f"{request_id} | Miner returns {len(synapse.veridex_response)} evidence items for statement."
        )
        return synapse

    def setup_axon(self):
        self.axon = bt.axon(wallet=self.wallet, config=self.config)
        bt.logging.info("Attaching forward function to axon")
        self.axon.attach(
            forward_fn=self.veridex_forward,
            blacklist_fn=self.blacklist_fn,
        )
        bt.logging.info(
            f"Serving axon on network: {self.config.subtensor.network} netuid: {self.config.netuid}"
        )
        self.axon.serve(netuid=self.config.netuid, subtensor=self.subtensor)
        bt.logging.info(f"Axon: {self.axon}")
        bt.logging.info(f"Starting axon server on port: {self.config.axon.port}")
        self.axon.start()

    def run(self):
        bt.logging.info("Setting up axon")
        self.setup_axon()
        bt.logging.info("Setting up proxy logger")
        self.setup_proxy_logger()
        bt.logging.info("Starting main loop")
        step = 0
        while True:
            try:
                if step % 60 == 0:
                    self.metagraph.sync()
                    bt.logging.info(
                        f"Block: {self.metagraph.block.item()} | "
                        f"Incentive: {self.metagraph.I[self.my_subnet_uid]}"
                    )
                step += 1
                time.sleep(1)
            except KeyboardInterrupt:
                self.axon.stop()
                bt.logging.success("Miner killed by keyboard interrupt.")
                break
            except Exception as e:
                bt.logging.error(traceback.format_exc())
                continue


if __name__ == "__main__":
    miner = Miner()
    miner.run()
