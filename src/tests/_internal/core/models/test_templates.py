from dstack._internal.core.models.templates import (
    EnvUITemplateParameter,
    IDEUITemplateParameter,
    NameUITemplateParameter,
    PythonOrDockerUITemplateParameter,
    RepoUITemplateParameter,
    ResourcesUITemplateParameter,
    UITemplate,
    WorkingDirUITemplateParameter,
)


class TestUITemplate:
    def test_parses_template(self):
        template = UITemplate.model_validate(
            {
                "type": "template",
                "name": "in-browser-ide",
                "title": "In-browser IDE",
                "parameters": [
                    {"type": "name"},
                    {"type": "ide"},
                    {"type": "resources"},
                    {"type": "python_or_docker"},
                    {"type": "repo"},
                    {"type": "working_dir"},
                    {
                        "type": "env",
                        "title": "Password",
                        "name": "PASSWORD",
                        "value": "$random-password",
                    },
                ],
                "configuration": {"type": "service", "port": 8080},
            }
        )

        assert [type(p) for p in template.parameters] == [
            NameUITemplateParameter,
            IDEUITemplateParameter,
            ResourcesUITemplateParameter,
            PythonOrDockerUITemplateParameter,
            RepoUITemplateParameter,
            WorkingDirUITemplateParameter,
            EnvUITemplateParameter,
        ]
        assert template.parameters[6] == EnvUITemplateParameter(
            type="env", title="Password", name="PASSWORD", value="$random-password"
        )
