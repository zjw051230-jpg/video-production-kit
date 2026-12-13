# Security

Do not commit API keys, cookies, access tokens, real project materials, customer scripts, generated media, databases, task logs, or production snapshots. Store credentials only in the local workspace's API configuration area and pass them to tools through local configuration.

Snapshot creation excludes `.codex`, `.git`, `4.apis`, `apis`, credential files, environment files, transient files, Python caches, and reparse points. Package validation also checks published text files for likely credentials and disallowed internal domains.

The toolkit relies on [media-production-env](https://github.com/zjw051230-jpg/media-production-env) for local environment setup. Existing `env4BC` installs remain supported. Local environment bundles must include a matching SHA-256 file and a valid manifest; an invalid explicitly selected bundle stops installation.

For a suspected vulnerability, use the private security reporting feature for the [official repository](https://github.com/zjw051230-jpg/video-production-kit). Do not include credentials or private project material in a public issue.
