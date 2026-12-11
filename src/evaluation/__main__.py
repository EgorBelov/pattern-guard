import argparse
import asyncio
import json
import os
from pathlib import Path
from xml.etree.ElementTree import ParseError
from zipfile import BadZipFile

from llm.config import LLMSettings
from moderation.profile import UnknownProfile

from .dataset import load_dataset
from .runner import compare, run, score_saved


def main():
    parser = argparse.ArgumentParser(description="Сравнить оценки с независимой разметкой")
    commands = parser.add_subparsers(dest="command", required=True)
    score = commands.add_parser("score", help="проверить сохранённые прогнозы")
    evaluate = commands.add_parser("run", help="получить новые прогнозы, по умолчанию mock")
    for command in (score, evaluate):
        command.add_argument("--dataset", type=Path, required=True)
    evaluate.add_argument("--profile", default="default")
    evaluate.add_argument("--without-context", action="store_true")
    evaluate.add_argument("--model")
    evaluate.add_argument("--external", action="store_true", help="отправить реплики настроенному провайдеру")
    diff = commands.add_parser("compare", help="разница двух отчётов")
    diff.add_argument("baseline", type=Path)
    diff.add_argument("candidate", type=Path)
    args = parser.parse_args()
    try:
        if args.command == "compare":
            result = compare(*(json.loads(path.read_text(encoding="utf-8"))
                               for path in (args.baseline, args.candidate)))
        else:
            rows, excluded = load_dataset(args.dataset)
            if args.command == "score":
                result = score_saved(rows, excluded)
            else:
                if args.external:
                    if args.model:
                        os.environ["LLM_MODEL"] = args.model
                    settings = LLMSettings.from_env()
                    if settings.provider == "mock":
                        parser.error("Для --external задайте LLM_PROVIDER и LLM_API_KEY")
                elif args.model:
                    parser.error("--model применим только с --external")
                else:
                    settings = LLMSettings("mock", "", "mock-v1", "", 1)
                result = asyncio.run(run(rows, excluded, settings, profile=args.profile,
                                         without_context=args.without_context))
    except UnknownProfile:
        parser.error("Неизвестный профиль")
    except (OSError, KeyError, TypeError, AttributeError, BadZipFile, ParseError, IndexError):
        parser.error("Проверьте пути и формат входных файлов")
    except ValueError as exc:
        # Never print a validation exception containing a user message.
        parser.error(str(exc) if type(exc) is ValueError else "Неверные данные или настройки")
    print(json.dumps(result, ensure_ascii=False, indent=2, allow_nan=False))
    return int(bool(result.get("errors")))


if __name__ == "__main__":
    raise SystemExit(main())
