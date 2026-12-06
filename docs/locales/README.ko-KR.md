# Gemini Computer Use MCP (v1.7.5) — 한국어 빠른 시작

> 이 배포 패키지의 기본 UI 언어는 **한국어 (`ko-KR`)**입니다(`package-locale.json` 참조). `Gemini MCP.exe` 우측 상단 드롭다운에서 언제든 9개 언어로 전환할 수 있으며, 설정은 `%LOCALAPPDATA%\GeminiComputerUseMCP\`에 저장됩니다.

## 1. 빠른 시작 (데스크톱 콘솔 & 원격 HTTPS)

1. 압축 파일을 영구 폴더에 압축 해제합니다.
2. PowerShell에서 `install.ps1`(또는 `uv sync`)을 실행하여 `.venv` 환경을 준비합니다.
3. **`Gemini MCP.exe`**를 실행하고 **안전 일상**(기본값) 또는 **전체 액세스** 모드를 선택한 후 **MCP 시작**을 클릭합니다.
4. **주소 복사**를 눌러 HTTPS MCP URL을 Gemini MCP 커넥터에 붙여넣습니다.

### 로컬 `--stdio` 모드 (Claude Desktop / Cursor / Codex)

```json
{
  "mcpServers": {
    "gemini-computer-use": {
      "command": "gemini-computer-use-mcp",
      "args": ["--stdio"]
    }
  }
}
```

## 2. 터널 및 OAuth 2.1 구성

- 터널 구성은 `.state/`에 저장되며, **OAuth 2.1 동적 클라이언트 기록(`oauth-clients.json`), 언어 기본 설정 및 업데이트 상태는 `%LOCALAPPDATA%\GeminiComputerUseMCP\`에 영구 보존**됩니다.
- 자동 업데이트 시 `SHA256SUMS.txt`를 검증하고 사용자 설정과 OAuth 자격 증명을 그대로 유지하므로 클라이언트를 다시 연결할 필요가 없습니다.

## 3. 보안 가드레일

- 언제든 `Esc` 키로 즉시 긴급 중지할 수 있습니다. 암호 필드 보호, 삭제 확인, 창 바인딩 및 `data_roots` 경계가 항상 적용됩니다.

## 4. 문제 해결

- **포트 사용 중**: 이미 실행 중인 `Gemini MCP.exe` 또는 백엔드 프로세스를 종료한 후 다시 시도하세요.
- **업데이트 로그**: `%LOCALAPPDATA%\GeminiComputerUseMCP\update.log`를 확인하세요.
