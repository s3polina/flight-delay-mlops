"""Interactive diagnostics for the MLflow experiment and model registry."""

import argparse
import asyncio
import os
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from uuid import uuid4

from mlflow import MlflowClient
from mlflow.entities import Run
from mlflow.exceptions import MlflowException
from pydantic_ai import Agent, RunContext
from pydantic_ai.exceptions import AgentRunError
from pydantic_ai.models.openai import OpenAIChatModel
from pydantic_ai.providers.openai import OpenAIProvider
from pydantic_ai.usage import UsageLimits

BASELINE = "baseline_logreg"


@dataclass
class Settings:
    client: MlflowClient
    tracking_uri: str
    experiment: str
    model_name: str
    alias: str
    report_dir: Path


def run_details(run: Run) -> dict:
    return {
        "run_id": run.info.run_id,
        "experiment_id": run.info.experiment_id,
        "name": run.info.run_name,
        "metrics": run.data.metrics,
    }


def champion_details(settings: Settings) -> dict:
    version = settings.client.get_model_version_by_alias(
        settings.model_name, settings.alias
    )
    if not version.run_id:
        raise ValueError("У версии модели отсутствует связанный MLflow Run.")
    run = settings.client.get_run(version.run_id)
    return {
        **run_details(run),
        "model": settings.model_name,
        "alias": settings.alias,
        "version": version.version,
    }


def baseline_details(settings: Settings) -> dict:
    experiment = settings.client.get_experiment_by_name(settings.experiment)
    if experiment is None:
        raise ValueError(f"Эксперимент {settings.experiment} не найден.")
    runs = settings.client.search_runs(
        [experiment.experiment_id],
        filter_string=f"tags.mlflow.runName = '{BASELINE}' AND attributes.status = 'FINISHED'",
        order_by=["attributes.start_time DESC", "attributes.run_id DESC"],
        max_results=1,
    )
    if not runs:
        raise ValueError(
            f"Нет завершённого запуска {BASELINE}. Сначала запусти обучение."
        )
    return run_details(runs[0])


def save_report(settings: Settings) -> Path:
    champion = champion_details(settings)
    baseline = baseline_details(settings)
    metrics = sorted(champion["metrics"].keys() & baseline["metrics"].keys())
    now = datetime.now(UTC)
    lines = [
        f"# Сравнение {settings.model_name}@{settings.alias} с baseline",
        "",
        f"Дата (UTC): {now.isoformat(timespec='seconds')}",
        "",
        f"Версия модели: {champion['version']}",
        "",
    ]
    for label, run in [("Champion", champion), ("Baseline", baseline)]:
        link = (
            f"{settings.tracking_uri.rstrip('/')}/#/experiments/"
            f"{run['experiment_id']}/runs/{run['run_id']}"
        )
        lines.append(f"- {label}: [{run['run_id']}]({link})")
    lines.extend(
        [
            "",
            "| Метрика | Champion | Baseline | Разница |",
            "| --- | ---: | ---: | ---: |",
        ]
    )
    for metric in metrics:
        current = champion["metrics"][metric]
        reference = baseline["metrics"][metric]
        lines.append(
            f"| {metric} | {current:.6g} | {reference:.6g} | {current - reference:+.6g} |"
        )
    if not metrics:
        lines.extend(["", "У запусков нет общих метрик."])
    lines.extend(
        ["", "Baseline — последний завершённый baseline_logreg в эксперименте.", ""]
    )
    settings.report_dir.mkdir(parents=True, exist_ok=True)
    file = settings.report_dir / f"comparison-{now:%Y%m%dT%H%M%SZ}-{uuid4().hex[:8]}.md"
    with file.open("x", encoding="utf-8") as report:
        report.write("\n".join(lines))
    return file


def build_agent(model: OpenAIChatModel, *, allow_report: bool) -> Agent[Settings, str]:
    agent = Agent(
        model,
        deps_type=Settings,
        instructions=(
            "Ты помощник по MLflow проекта Flight Delay. Отвечай по-русски. "
            "Версию модели и метрики получай из инструментов. Не придумывай значения. "
            "Сохраняй отчёт только по явной просьбе пользователя. "
            "Если инструмент записи недоступен, объясни, что нужен флаг --allow-report. "
            "Если инструмент вернул ошибку, сообщи о ней. "
            "Alias указывает на версию в реестре, а запущенный API загружает модель при старте."
        ),
    )

    @agent.tool
    def get_champion(ctx: RunContext[Settings]) -> dict:
        """Получить версию модели по alias и метрики связанного запуска MLflow."""
        return champion_details(ctx.deps)

    @agent.tool
    def get_baseline(ctx: RunContext[Settings]) -> dict:
        """Получить метрики последнего завершённого baseline_logreg."""
        return baseline_details(ctx.deps)

    if allow_report:

        @agent.tool
        def save_comparison(ctx: RunContext[Settings]) -> str:
            """Сохранить Markdown-отчёт о сравнении версии под alias с baseline."""
            return str(save_report(ctx.deps))

    return agent


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("question", help="Вопрос или команда для агента")
    parser.add_argument(
        "--allow-report", action="store_true", help="Разрешить сохранение отчёта"
    )
    args = parser.parse_args()
    base_url = os.getenv("BASE_URL", "https://ftii.llm.actcognitive.org/v1")
    api_key = os.getenv("API_KEY")
    if not api_key:
        parser.exit(
            2, "Укажи API_KEY в .env и запусти команду с uv run --env-file .env.\n"
        )
    uri = os.getenv("MLFLOW_TRACKING_URI", "http://localhost:5000")
    settings = Settings(
        client=MlflowClient(tracking_uri=uri),
        tracking_uri=uri,
        experiment=os.getenv("MLFLOW_EXPERIMENT_NAME", "flight-delay"),
        model_name=os.getenv("MODEL_NAME", "flight-delay-classifier"),
        alias=os.getenv("MODEL_ALIAS", "champion"),
        report_dir=Path("agent-reports"),
    )
    model = OpenAIChatModel(
        os.getenv("LLM_MODEL", "bonsai2-27b"),
        provider=OpenAIProvider(base_url=base_url, api_key=api_key),
    )
    agent = build_agent(model, allow_report=args.allow_report)
    try:
        result = asyncio.run(
            agent.run(
                args.question, deps=settings, usage_limits=UsageLimits(request_limit=6)
            )
        )
    except (AgentRunError, MlflowException, OSError, ValueError) as exc:
        parser.exit(1, f"Ошибка агента: {exc}\n")
    print(result.output)


if __name__ == "__main__":
    main()
