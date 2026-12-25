from contextlib import contextmanager
from datetime import datetime, timedelta
from uuid import uuid4

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from carbonserver.api.infra.database.sql_models import (
    Base,
    Experiment as SqlModelExperiment,
    Organization as SqlModelOrganization,
    Project as SqlModelProject,
)
from carbonserver.api.infra.repositories.repository_experiments import (
    SqlAlchemyRepository,
)
from carbonserver.api.schemas import ExperimentReport


def _make_session_factory():
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)
    SessionLocal = sessionmaker(bind=engine)

    @contextmanager
    def session_factory():
        session = SessionLocal()
        try:
            yield session
        finally:
            session.close()

    return session_factory


def test_get_project_detailed_sums_by_experiment_coalesces_null_emissions_to_zero():
    session_factory = _make_session_factory()
    org_id = uuid4()
    project_id = uuid4()
    experiment_id = uuid4()
    now = datetime.now()

    with session_factory() as session:
        session.add(
            SqlModelOrganization(
                id=org_id,
                name="Test Org",
                description="Test org description",
            )
        )
        session.add(
            SqlModelProject(
                id=project_id,
                name="Test Project",
                description="Test project description",
                organization_id=org_id,
                public=False,
            )
        )
        session.add(
            SqlModelExperiment(
                id=experiment_id,
                timestamp=now,
                name="No Runs Experiment",
                description="Experiment with no emissions in date range",
                project_id=project_id,
            )
        )
        session.commit()

    repo = SqlAlchemyRepository(session_factory=session_factory)
    results = repo.get_project_detailed_sums_by_experiment(
        project_id=project_id,
        start_date=now - timedelta(days=30),
        end_date=now + timedelta(days=1),
    )

    assert len(results) == 1
    report = ExperimentReport.model_validate(results[0], from_attributes=True)
    assert report.experiment_id == experiment_id
    assert report.emissions == 0.0
    assert report.cpu_power == 0.0
    assert report.gpu_power == 0.0
    assert report.ram_power == 0.0
    assert report.cpu_energy == 0.0
    assert report.gpu_energy == 0.0
    assert report.ram_energy == 0.0
    assert report.energy_consumed == 0.0
    assert report.duration == 0.0
    assert report.emissions_rate == 0.0
    assert report.emissions_count == 0
