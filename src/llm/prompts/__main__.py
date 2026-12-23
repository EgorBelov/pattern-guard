"""Print one assembled system instruction without user data or a provider call."""
import argparse
import sys

from registry import get_registry
from .builder import VERSIONS, load_prompts


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--mode', choices=VERSIONS, default='standard')
    parser.add_argument('--guard', action='store_true')
    parser.add_argument('--context', action='store_true')
    parser.add_argument('--retry', action='store_true')
    parser.add_argument('--classes', nargs='+')
    args = parser.parse_args()
    registry = get_registry()
    if args.classes:
        if set(args.classes) - set(registry.codes):
            parser.error('specify --classes from: ' + ', '.join(registry.codes))
        registry = registry.select(tuple(args.classes))
    elif args.mode == 'refinement':
        parser.error('--mode refinement requires --classes')
    prompts = load_prompts(registry, mode=args.mode, prompt_injection_guard=args.guard)
    if args.retry and not prompts.retry:
        parser.error('this mode retries the original instruction; omit --retry')
    text = prompts.for_request(args.context, args.retry)
    print(f'v{prompts.version} · registry {registry.version} · {len(text)} chars', file=sys.stderr)
    print(text)


if __name__ == '__main__':
    main()
