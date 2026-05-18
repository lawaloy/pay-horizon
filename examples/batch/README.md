# Batch profile lists

Copy `projects.in.example` to e.g. `projects.in`, edit the paths, then:

```bash
python -m payhorizon.cli scan --profiles-list examples/batch/projects.in
```

Paths are resolved relative to the list file. See
`payhorizon.core.projects_list` for the full format.
