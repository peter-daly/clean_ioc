import subprocess
import sys
from textwrap import dedent
from typing import TYPE_CHECKING, assert_type

import pytest

if TYPE_CHECKING:
    import clean_ioc
    import clean_ioc.graph_analysis as graph_analysis
    import clean_ioc.matrix as matrix
    import clean_ioc.policies as policies
    from clean_ioc import BuildMatrix, GraphSelectionError, PolicyPack

    assert_type(GraphSelectionError("missing"), graph_analysis.GraphSelectionError)
    assert_type(BuildMatrix([], "production"), matrix.BuildMatrix)
    assert_type(PolicyPack("architecture", []), policies.PolicyPack)
    assert_type(clean_ioc.graph_analysis.GraphSelectionError("missing"), graph_analysis.GraphSelectionError)
    assert_type(clean_ioc.matrix.BuildMatrix([], "production"), matrix.BuildMatrix)
    assert_type(clean_ioc.policies.PolicyPack("architecture", []), policies.PolicyPack)


def _run_fresh_python(code: str) -> None:
    result = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True)  # noqa: S603
    assert result.returncode == 0, result.stderr


def test_container_build_and_resolution_leave_advanced_modules_unloaded():
    _run_fresh_python(
        dedent("""\
        import sys

        from clean_ioc import ContainerBuilder
        import clean_ioc

        advanced = {"graph_analysis", "matrix", "policies"}
        module_names = {f"clean_ioc.{name}" for name in advanced}
        assert module_names.isdisjoint(sys.modules)
        assert advanced.union(clean_ioc.__all__) <= set(dir(clean_ioc))
        assert not hasattr(clean_ioc, "nonexistent_export")
        assert module_names.isdisjoint(sys.modules)

        class Service:
            pass

        builder = ContainerBuilder()
        builder.register(Service)
        with builder.build() as container:
            assert isinstance(container.resolve(Service), Service)
        assert module_names.isdisjoint(sys.modules)
        """)
    )


@pytest.mark.parametrize(
    "module, exports",
    [
        (
            "graph_analysis",
            "ActivationObligation ActivationReport ActivationScenario ContextualCacheCertainty ContextualCacheFinding "
            "DependencyImpact ExecutionRelationship GraphIndex GraphReference GraphRelationship GraphSelectionError "
            "GraphSlice ImpactRoot SharedDependency SharingGroup SharingReport",
        ),
        (
            "matrix",
            "BuildMatrix BuildVariant MatrixContext MatrixPolicy MatrixReport VariantReport "
            "require_valid_variants same_entrypoints semantic_drift",
        ),
        (
            "policies",
            "PolicyPack Layer PolicyPackEntry capability_boundary forbid_dependency forbid_runtime_access layering "
            "require_decorator require_lifespan require_tags",
        ),
    ],
)
@pytest.mark.parametrize(
    "first_access",
    [
        "from clean_ioc import {sample}",
        "from clean_ioc.{module} import {sample}",
        "import clean_ioc\nclean_ioc.{module}",
    ],
    ids=["root-first", "module-first", "module-attribute-first"],
)
def test_advanced_compatibility_exports_have_original_identities(module: str, exports: str, first_access: str):
    names = exports.split()
    _run_fresh_python(
        first_access.format(module=module, sample=names[0])
        + "\n"
        + dedent(f"""\
        import sys
        import clean_ioc

        implementation = sys.modules["clean_ioc.{module}"]
        other_modules = {{"clean_ioc.graph_analysis", "clean_ioc.matrix", "clean_ioc.policies"}} - {{
            implementation.__name__
        }}
        assert other_modules.isdisjoint(sys.modules)
        assert clean_ioc.{module} is implementation
        assert set({names!r}) <= set(clean_ioc.__all__)
        for name in {names!r}:
            assert getattr(clean_ioc, name) is getattr(implementation, name), name
        """)
    )


def test_wildcard_import_uses_all_and_preserves_compatibility_exports():
    _run_fresh_python(
        dedent("""\
        import sys
        import clean_ioc

        assert "clean_ioc.sarif" not in sys.modules
        assert "sarif" in dir(clean_ioc)
        assert clean_ioc.sarif is sys.modules["clean_ioc.sarif"]

        namespace = {}
        exec("from clean_ioc import *", namespace)
        del namespace["__builtins__"]
        assert namespace == {name: getattr(clean_ioc, name) for name in clean_ioc.__all__}
        """)
    )
