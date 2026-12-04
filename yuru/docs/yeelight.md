# Waybar에서 Yeelight 제어

동작의 기준은 [조명 조절 기능 명세](yeelight-spec.md)다.
명세와 충돌하는 동작은 넣지 않는다. 여기 없는 동작은 구현하기 전에 사용자에게 묻는다.
이 문서는 설치, 검색, 요청 제한, 복원 절차다.

바의 자리, 조절창의 기본 네 줄과 선택적 화면 동기화 줄, 4px 간격, 이름 편집의 저장 규칙은 명세와 같다.
선택, 전원, 색, 휠, 바의 `!`, 우클릭도 명세를 따른다.

창은 Waybar의 높이+아래 여백을 읽고, Codex/Grok의 native GTK 툴팁에서 실측한
4px 간격을 바 위에 둔다. 숫자 표시에 마우스를 올렸을 때 추가 툴팁이 조절창을
덮지 않도록 light의 hover 툴팁은 끈다. layer-shell 기본값은 Waybar의
exclusive zone까지 피하므로 margin만 주면 38px 예약 공간을 중복 계산해 창이 떨어졌다.
팝업의 exclusive zone을 -1로 지정해 예약 영역 계산을 피하고, 명시한 bar 높이·여백만
한 번 적용한다. 오른쪽 위치는 같은 폰트의 Pango 시계 폭·패딩과 마이크 표시 폭으로 계산한다.

클릭 명령은 사용자 Waybar가 넘기는 `WAYBAR_OUTPUT_NAME`을 사용한다. 그 실행 파일은 설치된 Arch `waybar`와 같은 업스트림 버전으로 빌드한다.
새 프로세스의 출력 인자를 GApplication command-line 경로로 기존 창에도 전달한다.
같은 출력에서는 열기/닫기, 다른 출력에서 클릭하면 그 화면으로 이동해 열린다.
포커스된 앱의 출력으로 추정하지 않는다. 실행 오류는 런타임의
`yuru-yeelight-popup.log`에만 기록한다.

Waybar가 실행한 helper는 `/usr/bin/python3 -Es`를 명시적으로 사용한다.
세션 PATH에 프로젝트 가상환경이 앞서면 `python3`가 시스템의 PyGObject(`gi`)를 찾지 못해
창 생성 전에 종료될 수 있다. `-E`는 Python 환경 변수, `-s`는 사용자 site-packages의
영향을 제외하고 시스템 GTK 바인딩을 읽게 한다. watch·클릭·휠도 같은 실행 경로를 쓴다.

## 화면 동기화

호스트 프로필 `~/.config/yuru-yeelight/ambient.json`이 있을 때만 `light` 조절창에 옵션을
표시한다. 프로필에는 `interface`, `port`, 출력의 `make`·`model`·`serial`, 그리고
`lamps`의 MAC별 `[밝기 상한, 채도 비율, 어두워지는 시정수(초)]`를 둔다.
`application`을 생략하면 지정한 출력 전체를 따라간다. Wayland 앱 ID를 지정하면
해당 앱이 지정한 출력에서 포커스될 때 동작한다.
호스트의 사설 LAN 방화벽은 그 인터페이스에서 등록한 조명들의 역방향 TCP만 허용한다.

화면은 GPU Screen Recorder와 FFmpeg로 초당 10회의 작은 SDR 프레임을 메모리로 받아
중앙·중상단에서 넓은 색을 찾는다. 밝은 중성 여백이 화면을 둘러싸고 대비가 있는 넓은
영역이 이어져 있으면, 창 모드 영상의 색과 밝기가 흰 페이지에 묻히지 않도록 그 영역에
맞춘다. HDR 출력에서 GSR이 SDR 저장용으로 낮춘 중간톤은
Sway의 SDR 기준 흰색과 GSR의 감마를 이용해 선형 영역에서 조명 기준으로 환산한다.
`hdr_ambient_white`(기본 180 cd/m²)는 조명에만 적용하며 모니터 설정은 바꾸지 않는다.
잘린 최고 하이라이트를 복구하지 않고 작은 밝은 픽셀도 억제한다. Python Pillow가 필요하다.
별도 user unit에서 캡처
바이너리를 시작해 LAN 서비스에는 기존 `NoNewPrivileges`를 유지한다. 녹화 파일이나
스크린샷은 남기지 않는다.

동기화 시작 전에 이전 상태를 `~/.local/state/yuru-yeelight/ambient-restore.json`에 저장하고
밝기를 1%로 낮췄는지 읽어 확인한다. 활성 동기화는 Music Mode에서 RGB와 밝기를 같은
프레임에 연달아 보내지 않는다. 전원 끄기·잠금·옵션 끄기에 복원하며, 중단·네트워크 오류로
복원을 못 마치면 다음 연결에서 같은 조명이 확인됐을 때 이어서 복원한다. 수동 조작은
동기화를 먼저 끝내고 이전 상태를 복원한 뒤 일반 제어로 보낸다. 전체 출력 모드에서는
이때 동기화 옵션을 `끔`으로 저장한다.

Music Mode는 명령 제한을 받지 않지만 프레임별 성공 응답이나 상태 알림을 기대할 수 없다.
일반 전원·밝기·색상에는 응답이 있는 기존 연결과 요청 병합을 사용한다. 옵션을 끈 뒤
복원이 끝나면 호스트 프로필과 호스트 전용 방화벽 규칙을 제거할 수 있다. 선택값은
`ambient-enabled.json`에 별도로 저장한다. 복원 기록이나 프로필의 호스트 값은 공개
테마 저장소에 보관하지 않는다.

## 검색과 상태 구조

`templates/waybar/scripts/yeelight.py`가 LAN 제어와 Unix RPC를 공유한다. 각 출력의
Waybar와 GTK 패널이 같은 사용자 서비스에 연결하므로 조명 TCP 연결을 중복 생성하지 않는다.
IP·공유기·인터페이스 이름을 설정하거나 저장하지 않는다. 활성 물리 인터페이스의 RFC1918 IPv4를
매번 찾고 Yeelight의 UDP `239.255.255.250:1982`로 검색한다. 공인 uplink·VPN은 제외한다.

멀티캐스트에 응답하지 않는 기기를 위해 첫 검색·수동 검색과 120초 간격 보조 검색에서
직접 연결된 /24 이하 사설 LAN의 TCP 55443을 전체 검색 12개와 빠른 재검색 4개, 합계 최대 16개씩 확인한다. 더 큰 LAN은 커널의
neighbor 목록만 확인한다. 포트 응답만으로 조명으로 등록하지 않고 `get_prop`의 모델·전원 등
응답을 검증한다. 보조 검색에서는 neighbor의 MAC을 기기 식별자로 사용한다. 표준 검색은
기기가 광고한 지원 명령을 쓰며 보조 검색은 읽힌 속성으로 지원 기능을 추정한다.
지원하지 않는 명령이나 색온도 범위는 기기의 오류 응답을 패널에 표시한다.

표준 검색 주기는 약 30초이고 상태는 TCP 알림과 45초 주기의 재조회로 갱신한다.
전체 subnet 검색은 별도 스레드에서 실행하고, 아직 등록하지 못한 neighbor 기기는 10초마다
따로 확인한다. 주소별 진행 상태와 온라인 연결을 확인해 중복 TCP 검색을 막는다.
전체 검색이 오래 걸리거나 첫 조회가 실패해도 다음 120초 검색까지 기다리지 않는다.
조명별 연결이 끊기면 자동 재접속하며 재검색으로 주소 변경을 반영한다. 과거에 대기하던
명령은 연결이 끊기면 취소한다. 슬라이더·휠 명령은 마지막 값으로 합치고 명령 전송량을 제한한다.
팝업의 기기 선택 전환 중에는 조작을 막고 이전 상태 응답과 지연 슬라이더 명령을 버린다.

`~/.local/state/yuru-yeelight/selection.json`에는 선택한 기기 식별자 또는 `all`과
선택적으로 `names: {기기 ID: 표시 이름}`을 0600으로 저장한다. 선택 변경·재검색·서비스
재시작 후에도 별칭을 유지한다. 검색 응답의 원래 기기 이름은 별도로 유지한다.
IP는 메모리에만 두며, 조명의 전원 기본값이나 전원 복구 설정은 변경하지 않는다.
RPC는 `$XDG_RUNTIME_DIR/yuru-yeelight.sock`의 0600 Unix 소켓이다. 네트워크 서버 포트를 열지 않는다.

## 입력과 요청 제한

첫 휠 입력은 즉시 전송 루프를 깨운다. 연속 입력은 마지막 값으로 합쳐, 입력이
60ms 조용해지거나 첫 대기값 이후 150ms가 되면 최신값을 보낸다. 따라서 휠 한 칸마다
물리 조명 요청 하나가 반드시 생기지 않으며, 계속 돌리는 동안에도 반영이 멎지 않는다.
밝기 최솟값·최댓값에서 같은 값이 되는 입력은 전송하지 않는다. 팝업의 입력 병합은
20ms/최대 40ms로 짧게 두고 실제 LAN 병합은 백엔드에서 한다.

기존 1.25초 고정 전송 간격, 100ms 폴링 대기, 슬라이더 ACK 직렬 대기를 제거했다.
소켓 깨우기·TCP_NODELAY를 사용하고 절대값 슬라이더 명령만 최대 두 개까지 진행한다.
오래된 ACK나 속성 조회가 더 최근 요청값을 덮지 않도록 세대를 확인한다. 확정된 `props`와
대기 중인 `pending`은 구분하며, Waybar는 100ms마다 확인하고 값이 달라질 때만 출력한다.

LAN 프로토콜의 연결당 분당 60개·기기 전체 분당 144개 제한을 고려해, 자체 전송은
연결당 48개/60초 및 전체 120개/60초로 제한한다. 다른 클라이언트 트래픽과 펌웨어의
집계 방식까지 추적할 수는 없다. 실제 `client quota exceeded` 응답을 받으면 60초간
제어·상태 조회를 멈추고 최종 절대값과 전원 의도만 보관한다. 대기 중 입력을 다시 쌓아
한꺼번에 재생하지 않는다. 런타임의 `yuru-yeelight.budget.json`(0600)에 식별자와
최근 전송 시각·대기 만료 시각을 저장해 서비스 재시작이 제한을 초기화하지 않게 한다.
IP·계정·비밀정보는 기록하지 않는다. 검증한 기기의 MAC·모델·지원 기능·최근 확정 속성도
이 런타임 캐시에 보관한다. 서비스가 다시 시작되면 현재 neighbor의 같은 MAC을 찾아
식별 조회용 연결을 새로 열지 않고 기존 방식의 지속 TCP 연결로 복구한다. 새 속성 조회가
성공하기 전에는 `stale`로 구분해 오래된 수치를 확정값으로 표시하지 않는다.

제한이 분당 1회 조회에서도 계속되고 실제 가동 시간이 긴 경우에는
[제조사가 확인한 약 49.7일 후 quota 타이머 오류](https://forum.yeelight.com/t/topic/15756/18)도
가능하다. 이 경우 제조사는 실제 전원 재연결을 안내한다. 소프트웨어의 off/on은 재부팅이 아니다.
이번 호스트의 가동 시간·재연결·복구 결과는 비공개 호스트 문서에 기록한다.
펌웨어 자체의 영구 수정이나 업데이트를 했다고 표현하지 않는다.

## 적용과 복원

필요 패키지는 `python`, `python-gobject`, `gtk3`, `gtk-layer-shell`, `iproute2`, `libnotify`다.
조명 앱에서 LAN 제어를 켜고 PC와 같은 사설 LAN에 연결한다. 생성기는 아래 파일을 기존
설치 기록에 통합하므로 재생성·다음 로그인도 같은 기본 경로를 쓴다.

```bash
cd ~/dotfiles/yuru
python install_waybar.py
python theme.py build
python theme.py update --live \
  --only .config/waybar/config.jsonc --only .config/waybar/style.css \
  --only .config/waybar/scripts/yeelight.py \
  --only .config/waybar/scripts/yeelight-popup.py \
  --only .config/waybar/scripts/yeelight.css \
  --only .config/systemd/user/yuru-yeelight.service
systemctl --user daemon-reload
systemctl --user enable --now yuru-yeelight.service
pkill -USR2 -x waybar
```

최초 테마 설치는 README의 offline install 절차를 사용한 뒤 사용자 서비스를 활성화한다.
Waybar도 서비스가 없으면 시작을 요청하지만 로그인 자동 시작은 위 enable 상태로 관리한다.
백엔드 코드를 갱신했으면 `systemctl --user restart yuru-yeelight.service`를 실행한다.
열린 패널은 닫았다가 다시 열어 갱신된 UI를 읽는다.

**전체 테마 복원 전 필수:** Waybar가 종료된 offline 복원 세션에서
`systemctl --user disable --now yuru-yeelight.service`를 먼저 실행하고 README의
`theme.py restore`를 수행한다. 이어 `systemctl --user daemon-reload`를 실행한다.
실행 중인 Waybar의 watch는 서비스를 다시 시작하므로 먼저 종료해야 한다.
이 절차가 서비스 프로세스와 `default.target.wants` 링크가 남는 것을 막는다.
선택 기록까지 지우려면 복원 후 `~/.local/state/yuru-yeelight/selection.json`만 별도로 삭제한다.

기능만 숨기려면 원본 Waybar `modules-right`에서 `custom/yeelight`를 제거하고 config를
선택 갱신·재읽기한 다음 패널을 닫고 서비스를 disable --now 한다. 원본 모듈 정의와 파일은
재활성화를 위해 유지할 수 있다. 이때도 IP 설정이나 별도 시험 실행 경로는 필요 없다.

## 검증

아래 검사는 명세 반영 전의 구현을 확인한 기록이다. 바 우클릭으로 이름 편집에 들어가던 동작은 그때의 검사다. 지금의 바 우클릭은 전원 토글이다.

2026-11-07: 모의 TCP·RPC를 포함한 백엔드 44개, 테마 설치·복원 및 기존 Waybar 서비스와
및 Waybar 설치·마이그레이션 5개와 함께 총 95개 테스트 통과. `python verify_yeelight.py`는 격리 Sway·가짜 조명으로 GTK 패널을
렌더하고 HSV 색 표시, 기기 선택 직후의 명령 차단, 오래된 상태 무시, 슬라이더 최종 값 병합,
전체/개별 범위, 혼합 값 표시, 오프라인 조작 비활성화와 4px 간격을 확인한다. 같은 검사에서 PATH 앞에 실패하는 가짜 Python을 놓고 배포된 on-click 명령을 그대로 사용한다.
두 출력의 실제 Waybar 클릭으로 열기·닫기·재열기·출력 이동을 확인한다. 실제 포인터와
키보드로 개별 선택·우클릭 편집·저장·취소·초기화·오프라인 수정·바 우클릭 진입을 검사한다.
한글 조합 중 Enter가 미완성 문자열을 저장하지 않는 IME 보호도 확인한다. [패널 샘플](../verification/yeelight-panel.png)은
가짜 기기/수치이며 개인 LAN 식별자를 포함하지 않는다.

실제 호스트의 기기 검색·제어·서비스 재시작·지속성 확인 범위는 private-configs의 호스트 문서에
기록한다. 격리 검증이나 저장 구조 확인을 실제 재부팅·재로그인 검증으로 간주하지 않는다.

프로토콜 근거: [Yeelight 공식 LAN 규격](https://www.yeelight.com/download/Yeelight_Inter-Operation_Spec.pdf).
