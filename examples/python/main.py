from wit.exports.wasi import cli_v0_2


@cli_v0_2.run.guest
class Run(cli_v0_2.Run):
    def run(self) -> None:
        print("Hello from Python WASM!")
