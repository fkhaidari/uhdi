import argparse
import json
import os
from pathlib import Path
import subprocess
import shutil
import tempfile
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / 'converter/src'))
parser = argparse.ArgumentParser(
    description='Compile FIRRTL with UHDI or open typed waves.')
commands = parser.add_subparsers(dest='command', required=True)
compile_parser = commands.add_parser('compile')
compile_parser.add_argument('firrtl', type=Path)
compile_parser.add_argument('--hierarchy', choices=('native', 'source'), default='native',
                            help='Select Tywaves-compatible or source instance names.')
compile_parser.add_argument('--out', type=Path, required=True)
compile_parser.add_argument('--firtool',
                            default=os.environ.get('FIRTOOL', 'firtool'))
view_parser = commands.add_parser('view')
view_parser.add_argument('directory', type=Path)
view_parser.add_argument('--vcd', type=Path, required=True)
view_parser.add_argument('--top', required=True)
view_parser.add_argument('--extra-scopes', nargs='+', required=True)
view_parser.add_argument('--viewer',
                         default=os.environ.get('TYWAVES', 'surfer-tywaves'))
args = parser.parse_args()
if args.command == 'compile':
  output = args.out.resolve()
  if output.exists() and any(output.iterdir()):
    parser.error('--out must be empty')
  (output / 'verilog').mkdir(parents=True, exist_ok=True)
  (output / 'hgldd').mkdir()
  subprocess.run([
      args.firtool, '-g', '--emit-uhdi=' + str(output / 'uhdi.json'),
      '--split-verilog', '-o',
      str(output / 'verilog'),
      str(args.firrtl.resolve())
  ],
                 check=True)
  from uhdi2.v2.to_hgldd import convert
  document = convert(json.loads((output / 'uhdi.json').read_text()),
                     native_hierarchy=args.hierarchy == 'native')
  (output / 'hgldd/design.dd').write_text(json.dumps(document, indent=2) + '\n')
  print(output)
else:
  viewer = shutil.which(args.viewer)
  if viewer is None:
    parser.error(f'viewer executable not found: {args.viewer}')
  # The viewer creates <top>.vcd in its working directory. Isolate that
  # output so a simulation named <top>.vcd can also be the input.
  with tempfile.TemporaryDirectory(prefix='typed-waves-') as work:
    subprocess.run([
        str(Path(viewer).resolve()),
        str(args.vcd.resolve()), '--hgldd-dir',
        str(args.directory.resolve() / 'hgldd'), '--top-module', args.top,
        '--extra-scopes', *args.extra_scopes
    ], cwd=work, check=True)
