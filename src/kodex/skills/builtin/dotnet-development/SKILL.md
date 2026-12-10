---
name: dotnet-development
description: Conventions for .NET / C# solutions
languages: [C#, F#, Razor]
manifests: [.NET]
keywords: [dotnet, csharp, c#, asp.net, nuget, efcore]
---
- Locate the solution (`*.sln`) and the project that owns the code you are changing (`*.csproj`). Check `TargetFramework`, `Nullable` and `LangVersion` before using newer language features.
- Follow the existing structure (layers, namespaces matching folders, DI registration in Program.cs/Startup.cs). Register new services the same way existing ones are registered.
- Respect nullable reference types: avoid `!` suppressions; validate inputs at public boundaries.
- Use `async`/`await` end to end; do not call `.Result` or `.Wait()` on tasks. Pass `CancellationToken` through when the surrounding code does.
- Database changes with EF Core need a migration; describe it rather than editing the database directly.
- Build with `dotnet build` on the specific project or solution, and test with `dotnet test` (optionally `--filter` for a narrow run). Read compiler warnings introduced by your change and fix them.
- Do not add NuGet packages unless asked; prefer what the solution already references.
