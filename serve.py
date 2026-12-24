"""Entry point: WebSocket serve protocol on 0.0.0.0:$PORT."""

import bridge
import harness

if __name__ == "__main__":
    bridge.run(harness.solve)
