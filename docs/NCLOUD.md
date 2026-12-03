# 네이버 클라우드: 모바일 설치와 운영 점검

## 0. Binance 현물 PAPER Worker (2026-11-29, 기존 서버 재사용)

기존 미국 주식 `astral-paper`·`/var/lib/astral`·`/etc/astral-paper`는 건드리지 않는다.
새 Worker는 별도 이미지 `astral-crypto:reviewed`, 저장소 `/var/lib/astral-crypto`,
서비스 `astral-crypto-paper`(메모리 256MB 제한)를 쓴다. Binance API 키는 필요 없다.
main 병합 후 서버 Termius에서 1회:

```bash
curl -s https://data-api.binance.vision/api/v3/time
cd /root/astral-stock-agent && git fetch origin main && git checkout --detach origin/main
sudo deploy/ncloud/crypto/prepare-crypto.sh
sudo nano /etc/astral-crypto/crypto.env
```

`crypto.env`에서 `CRYPTO_PAPER_ENABLED=true`, `CRYPTO_REPORTING_ENABLED=true`로 바꾸고
Telegram 두 값은 기존 `/etc/astral-paper/paper.env`와 같은 값을 직접 입력한다(채팅 금지).

```bash
sudo systemctl enable --now astral-crypto-paper
sudo journalctl -u astral-crypto-paper -n 20 --no-pager
sudo docker exec astral-crypto-paper python -m astral_stock_agent.crypto.worker status
```

- 매일 00:00 UTC(09:00 KST) 봉 시작 약 2분 뒤 판단·가상 체결·보고. `enable`로 재부팅 후 자동 시작.
- 30분 안에 처리 못 한 구간은 거래 없이 `skipped_late`로 기록·보고(소급 체결 없음).
- 긴급 정지: `sudo touch /var/lib/astral-crypto/KILL` (삭제하면 해제).
- 원장 손상·예상 외 오류 시 거래 중단 + Telegram 경고 1회. 자동 복구/재전송 없음.
  저장소를 지우거나 `prepare-crypto.sh`를 다시 실행하지 않는다.

### 0-1. 코드 갱신과 Binance Spot TESTNET 점검 (가상 자금)

```bash
cd /root/astral-stock-agent && git fetch origin main && git checkout --detach origin/main
sudo nohup deploy/ncloud/crypto/update-image.sh > /root/crypto-update.log 2>&1 &
sudo deploy/ncloud/crypto/testnet.sh setup
sudo nano /etc/astral-crypto/testnet.env
sudo deploy/ncloud/crypto/testnet.sh check
sudo deploy/ncloud/crypto/testnet.sh smoke
sudo deploy/ncloud/crypto/testnet.sh limit-smoke
```

- limit-smoke: 매수호가 -10% 지정가 매수(미체결 유지) → 미체결 목록·USDT 잠김 확인 → 취소 → 잠김 해제 확인.
- `update-image.sh`는 이미지 재빌드·유닛 갱신·PAPER 재시작만 하며 저장소/설정은 건드리지 않는다.
- testnet.env에는 가상 자금 환경 키만 넣는다(실계좌 키 금지). `BINANCE_TEST_ENV=testnet`은
  testnet.binance.vision HMAC 키, `BINANCE_TEST_ENV=demo`는 demo.binance.com(Demo Trading) 키.
  원장은 처음 쓴 환경에 고정되며 다른 환경은 별도 원장이 필요하다. 401/-2015는 키·환경 불일치다.
- smoke는 BTCUSDT 약 20 USDT 시장가 매수 후 같은 수량 매도. 불명확 결과는 `unknown`으로 남고
  `testnet.sh reconcile`로 거래소 조회 대조 전까지 신규 주문이 차단된다. Testnet은 월 1회쯤 초기화된다.

### 0-2. TESTNET Worker (매일 같은 전략으로 Testnet 실주문, PAPER와 별도)

```bash
sudo deploy/ncloud/crypto/testnet.sh worker-setup
sudo systemctl enable --now astral-crypto-testnet
sudo docker exec astral-crypto-testnet python -m astral_stock_agent.crypto.worker status --testnet
```

- 저장소 `/var/lib/astral-crypto-tn`, 설정 `/etc/astral-crypto/testnet-config.json`(예산 1000 USDT).
- 포트폴리오는 거래소 확인 체결로만 계산. 거래소 잔고가 원장 보유·현금보다 적으면(초기화 등) 정지+경고.
- 불명확 주문은 매분 조회 대조, 확인 전 신규 주문 차단. 긴급 정지: `sudo touch /var/lib/astral-crypto-tn/KILL`.

### 0-3. 독립 감시기 (10분마다, 읽기 전용)

```bash
sudo deploy/ncloud/crypto/watchdog-setup.sh
sudo systemctl enable --now astral-crypto-watchdog.timer
systemctl list-timers astral-crypto-watchdog.timer --no-pager
```

동작 신호 10분 이상 정지·halted·처리 시한 후 구간 미기록·전송 불명확 보고·긴급 정지·원장 읽기 불가를
항목별 하루 1회 Telegram 경고. Worker 저장소는 읽기 전용 마운트, 재시작·주문·복구 없음.

### 0-4. 두 번째 PAPER 계정 (tsmom30 비교, 가상 자금)

```bash
sudo deploy/ncloud/crypto/paper-tsmom30-setup.sh
sudo systemctl enable --now astral-crypto-paper-tsmom30
sudo docker exec astral-crypto-paper-tsmom30 python -m astral_stock_agent.crypto.worker status --storage-root /var/lib/astral-crypto-tsmom30
```

저장소 `/var/lib/astral-crypto-tsmom30`, 설정 `/etc/astral-crypto/paper-tsmom30-config.json`. 설치 스크립트가
감시기 유닛도 갱신해 이 계정을 함께 감시한다. 운영 전략(sma50) 교체가 아니라 비교용 병행 운영이다.

### 0-5. 일일 시장 분석 (역할④, 09:10 KST, 공개 데이터·주문 없음)

```bash
cd /root/astral-stock-agent && sudo deploy/ncloud/crypto/market-setup.sh
sudo systemctl enable --now astral-crypto-market.timer
sudo systemctl start astral-crypto-market.service; sudo journalctl -u astral-crypto-market -n 3 --no-pager
```

BTC·ETH 수익률·200일선 대비·30일 변동성·국면과 유동성 후보(거래대금·스프레드·상장 기간 필터)를
보고하고 `/var/lib/astral-crypto-market/scan-날짜.json`에 하루 1회 기록. 후보는 자동 편입 대상이 아니다.

### 0-6. 일일 원장 백업 (10:00 KST, 원본 읽기 전용, 14일 보관)

```bash
cd /root/astral-stock-agent && sudo deploy/ncloud/crypto/backup-setup.sh
sudo systemctl enable --now astral-crypto-backup.timer
sudo systemctl start astral-crypto-backup.service; sudo journalctl -u astral-crypto-backup -n 3 --no-pager
```

대상: Binance 세 계정·Testnet 시험 원장·감시기·시장분석·미국 주식 `/var/lib/astral`. SQLite는 온라인 백업
API로 일관 사본, `manifest.json`에 파일별 sha256, 원장 해시체인 재검증 후 날짜 폴더로 원자 게시.
같은 서버 디스크라 서버 손실에는 대비하지 못한다(외부 보관은 비용·승인 필요).

검증: `sudo docker run --rm --pull=never --user=10001:10001 --mount=type=bind,src=/var/lib/astral-crypto-backup,dst=/backup,readonly astral-crypto:reviewed python -m astral_stock_agent.crypto.backup --dest /backup --verify latest` (폴더명은 UTC 날짜)

복구(수동, 운영자 판단): 해당 서비스 정지 → 현재 저장소를 지우지 말고 `mv`로 옆에 보존 →
백업 날짜 폴더의 해당 디렉터리를 `cp -a`로 복사 → `chown -R 10001:10001`, 디렉터리 0700·파일 0600 확인 →
서비스 시작 → status로 체인 검증. 백업 이후 구간은 소급 생성되지 않고 skipped_late로 기록된다.

### 0-7. 주간 성과 비교 (월요일 09:20 KST, 읽기 전용)

```bash
cd /root/astral-stock-agent && sudo deploy/ncloud/crypto/weekly-setup.sh
sudo systemctl enable --now astral-crypto-weekly.timer
sudo systemctl start astral-crypto-weekly.service; sudo journalctl -u astral-crypto-weekly -n 3 --no-pager
```

세 계정의 7일·시작 이후 수익/최대낙폭/체결/수수료/실현손익/생략 구간과 같은 기록 가격의 동일가중
단순보유 비교. ISO 주당 1건. 최소 12주 전에는 전략 우열을 결론내지 않는다(사전 기준).

### 0-8. 주간 종목 발굴 (일요일 10:30 KST, 공개 데이터·자동 편입 없음)

```bash
cd /root/astral-stock-agent && sudo deploy/ncloud/crypto/discovery-setup.sh
sudo systemctl enable --now astral-crypto-discovery.timer
sudo systemctl start astral-crypto-discovery.service; sudo journalctl -u astral-crypto-discovery -n 3 --no-pager
```

시장 분석의 유동성 후보(BTC·ETH 제외 상위 10개)마다 추세·모멘텀·BTC 상관·변동성, 운영 규칙(sma50)
적용 성과(전체·최근 2년·보유 대비), BTC+ETH 포트폴리오 추가 시 Sharpe/낙폭 변화를 비용 포함으로 계산해
'추가 검토 후보/제외(사유)'로 보고. CPU 0.5 제한. 편입은 별도 Paper 시험과 사용자 승인 대상.

### 0-9. 세 번째 PAPER 계정 — 발굴 종목 동적 편입 (사용자 승인 2026-12-01, 가상 자금)

```bash
cd /root/astral-stock-agent && sudo deploy/ncloud/crypto/paper-dynamic-setup.sh
sudo systemctl enable --now astral-crypto-paper-dynamic
sudo docker exec astral-crypto-paper-dynamic python -m astral_stock_agent.crypto.worker status --storage-root /var/lib/astral-crypto-dynamic
```

거래 대상 = BTC·ETH + 발굴 '검토 후보' 2주 연속 종목(최대 3개, 2주 연속 탈락 시 매도). 알트 종목당 ≤25%,
합계 ≤40%, 나머지 BTC·ETH. 규칙 sma50·위험 게이트 동일. 발굴 기록은 읽기 전용으로만 읽고, 그 시점 이전
기록만 사용한다. 설치 스크립트가 감시기·주간 보고·백업 유닛을 갱신해 이 계정을 포함한다.

### 0-10. 네 번째 PAPER 계정 — 소형 종목 공격형 모멘텀 (사용자 승인 2026-12-03, 가상 1000 USDT)

```bash
cd /root/astral-stock-agent && sudo deploy/ncloud/crypto/paper-smallcap-setup.sh
sudo systemctl enable --now astral-crypto-paper-smallcap
```

후보군 = 발굴 소형 트랙 종목(시점 기준). 월요일(UTC)마다 21일 수익률 상위 3개(수익 양수·20일선 위) 각 1/3 전액 투자,
20일선 이탈 시 해당 종목만 매도. 일일 손실 15%·낙폭 60% 정리, 슬리피지 30bp. 보유하지 않은 후보의 시세 이상은 그 종목만 제외.

사용자 2026-11-16 선택. 자체 엔진을 사용하며 Astral 회신/구독은 필요하지 않다.
이 문서는 설치 준비이며 서버 생성·결제·실제 Paper 운영/Telegram 수신 증명이 아니다.
Render 설정은 참고용으로 남기고 양쪽 Worker를 동시에 활성화하지 않는다.

## 현재 설치의 확인 범위 — 2026-11-20

이번 사용자 Termius 출력/수신 보고로 검토 커밋8832a3c 설치, 개인 무료 키의 IBM/SPY
일봉100개·최신 거래일2026-11-19 검사, Telegram getMe/getChat 확인과 명시 승인된
고정 점검1건의 기존 Outbox sent/개인 실제 수신을 확인했다. 토큰/ID/가격 원문은 공개하지 않는다.
이는 사용자 제공 증거이며 에이전트가 서버에 직접 SSH 접속한 검증은 아니다.
설치/빈 저장소 초기화/고정 메시지를 다시 실행하지 않는다. Worker/후보/보고는 꺼짐이다.
재부팅 영속성·지속 메모리 충분성·실제 forward 원장/일일 보고는 아직 미완료다.
임시 swap 생성 안내는 부팅 후 활성화 증거가 아니므로 복구 점검에서 별도 확인한다.

모바일 동적 IP 문제 후 비밀번호 차단·공개키 전용 인증 설정과 새 공개키 연결 성공을
사용자 출력으로 확인했다. 실제 관리 접근 규칙은 비공개 운영 설정으로 보존한다.
키 전용 인증을 해제하거나 포트/권한을 추가하지 않는다. 브라우저 장애복구 콘솔은
공식 지원 답변상 PC용이며 iPhone의 SSH 대체 터미널로 안내하지 않는다.

SMA20 과거 재계산은 비용 포함 단순 보유 대비 손익·낙폭 열위로 운영 보류다.
원본15분봉/종가 체결·보호 주문을 일봉/다음 시가로 바꾸면 별도 후보이며 재현이 아니다.
research_indicators는 기간이 명시된 일봉 지표 계산만 추가하며 기존 Worker를 교체하지 않는다.
ChatGPT 개발 예약은 사용자 일시정지 지시를 유지한다. 아래 설치 안내는 신규 호스트용이다.

## 1. 모바일에서 먼저 할 일

1. https://www.ncloud.com 에서 한국 개인 계정을 만들고 국내 결제수단을 등록한다.
2. 콘솔의 한국 리전/VPC에서 Linux 서버를 검토한다. 초기 후보는 Micro-g3,
   1vCPU/1GB/기본 CB1/2 10GB, Ubuntu 22.04 또는 24.04다. 실제 제공 이미지와
   무료 대상/남은 기간/최종 견적을 확인한 뒤 생성한다. Micro의 성능·가용성은
   보장되지 않으며 이 프로그램의 실제 메모리 충분성은 아직 검증하지 않았다.
3. Public Subnet과 공인 IP 1개로 직접 인터넷을 이용한다. 별도 NAT Gateway,
   로드밸런서, 유료 DB, 도메인은 이 구성에 필요하지 않다. 생성 화면의 추가
   유료 옵션을 확인한다. 서버 무료 기간에도 IP/초과 통신/추가 디스크는 별도다.
4. SSH용 인증키는 개인의 안전한 위치에 보관한다. 채팅/GitHub에 올리지 않는다.
   ACG/Network ACL에서 관리용 SSH는 본인 접속 IP만 허용한다. 봇 웹 포트는
   열지 않는다. 외부 HTTPS와 DNS 등 필수 통신은 허용해야 한다.
5. 개인 휴대전화의 신뢰하는 SSH 클라이언트에서 접속한다. 해당 앱의 키 보관,
   비용, 호스트 키 지문을 확인한다. 군용 PC의 보안 제한을 우회하지 않는다.
   통신망/IP 변경 시 ACG 허용 IP를 바꾼다. 일반 서버 접속은 SSH이며 콘솔의
   장애복구용 접속 화면을 상시 브라우저 터미널로 가정하지 않는다.

한 단계씩 진행해도 된다. 화면 공유 시 인증키/비밀번호/카드/토큰/계좌 값은 가린다.
현재 연결 도구로 네이버 계정/서버에 직접 접근하는 기능은 확인되지 않았다.
사용자에게 API 키나 SSH 개인키를 채팅으로 보내도록 요청하지 않는다.

## 2. 서버 접속 후 설치 준비

아래는 새 전용 Ubuntu 호스트용이다. 기존 서버/복구 디스크에서는 실행하지 않는다.
먼저 공식 Docker Ubuntu 설치 안내에 따라 Docker Engine을 설치한다:
https://docs.docker.com/engine/install/ubuntu/ . 비공식 설치 스크립트를 실행하지 않는다.
`git`과 `flock`(util-linux)도 필요하다. 일반 사용자를 docker 그룹에 추가할 필요는 없다.

```bash
sudo apt-get update
sudo apt-get install -y git util-linux
git clone https://github.com/pstarline/astral-stock-agent.git
cd astral-stock-agent
git log -1 --format=%H
```

출력 커밋이 검토·CI 통과한 배포 대상인지 확인한다. 실행 전
`deploy/ncloud/prepare.sh`, Dockerfile, service를 검토한다. 최신 코드를 자동 pull하는
예약은 만들지 않는다. 스크립트는 초기 설치 전용이며 기존 경로/이미지를 덮어쓰지 않는다.

```bash
sudo bash deploy/ncloud/prepare.sh
```

Python3.11 이미지와 기존 앱을 로컬 빌드하고 UID/GID10001의 0700 저장소를 명시
초기화한다. 기존 UID/GID와 충돌하면 중단한다. Secret 없는 기본 설정은
`/etc/astral-paper/paper.env`(root 0600), 원장은 `/var/lib/astral`에 둔다.
서비스는 시작/활성화하지 않는다. 설치 중단 시 파일을 지우거나 스크립트를 반복하지 말고
부분 설치 상태를 대조한다. 이미지 빌드 공간 부족/OOM은 실제 호스트에서 확인해야 한다.

## 3. 영속 저장소 점검과 비공개 설정

```bash
sudo docker run --rm --pull=never --network=none --read-only --cap-drop=ALL \
  --security-opt=no-new-privileges:true --user=10001:10001 \
  --mount=type=bind,src=/var/lib/astral,dst=/var/lib/astral \
  astral-paper:reviewed python -m astral_stock_agent.host_storage inspect --directory /var/lib/astral
```

점검은 네트워크 없이 디렉터리 권한/초기화 완료/Worker 미완료 시도/Outbox 상태만
읽는다. 전체 회계/시세 진위/영속성/실제 수신 검증을 대신하지 않는다. 재부팅 후 같은
점검을 반복해 원장이 유지되는지 대조한다. 백업은 가격/원장/control/Outbox 전체를
Worker를 중지한 상태로 함께 보관한다. 백업 저장소 비용/접근은 별도 검토 대상이다.

`sudo nano /etc/astral-paper/paper.env`에서 기존 무료 시세 키/Telegram 값을 서버에
직접 입력한다. Docker env-file은 값 전체를 그대로 읽으므로 shell의 export/eval/source를
사용하지 않고 바깥 따옴표도 붙이지 않는다. PAPER_CONFIG_JSON은 한 줄 JSON이다.
키/채팅 식별자/가격/원장을 채팅·공개 로그·GitHub에 복사하지 않는다.

명시 후보 규칙·비용·가상 현금/수량·미국 종목·bootstrap 거래일은 별도 검증 후 설정한다.
이 가이드는 운영 전략이나 금액을 선정하지 않는다. 검증/승인 플래그는 근거 자체가 아니다.
기본 WORKER/CANDIDATE_APPROVED/REPORTING 세 값은 false로 유지한다.

## 4. 검증 후 별도로 활성화

저장소·실제 시세·후보 설정·전송 권한을 확인한 다음만 세 플래그를 true로 바꾼다.
초기 bootstrap 날짜는 실제 시작 거래일이어야 한다. 과거 날짜로 forward 실적을 만들지 않는다.

```bash
sudo systemctl start astral-paper
sudo systemctl status astral-paper --no-pager
sudo journalctl -u astral-paper -n 20 --no-pager
```

NYSE 폐장90분 뒤 오늘 거래일에 한 번 수집/기록/신규 보고를 시도한다. 지연 데이터나
실패는 중단한다. `active`만으로 운영 성공을 판단하지 않고 실제 저장된 거래일·큐 상태·
사용자의 Telegram 일일 수신을 대조한다. 최초일은 현금 기준선이며 가상 체결0일 수 있다.
실제 첫 실행과 복구를 검증한 뒤에만 부팅 시 시작을 설정한다:
`sudo systemctl enable astral-paper`. Docker/systemd 자동 재시도는 설정하지 않았다.
기존 Worker의 실패 latch와 영속 attempt 차단을 유지한다. 서비스가 살아 있어도
`halted`일 수 있으므로 로그와 상태 점검이 필요하다.

중지: `sudo systemctl stop astral-paper`. 코드 갱신/컨테이너 교체/서버 복원 때는 먼저
중지하고 원장/Outbox를 대조한다. 기존 컨테이너 이름 충돌을 자동 삭제하지 않는다.
pending/sending/unknown은 수신 여부를 확인하기 전 재전송하지 않는다. 스냅샷 복원은
이미 전송된 보고 상태를 되돌릴 수 있으므로 자동 재가동하지 않는다.

## 공식 근거와 남은 검증

- https://guide.ncloud-docs.com/docs/server-spec-vpc — Micro 제한/기본 저장소
- https://guide.ncloud-docs.com/docs/server-access-vpc — SSH/공인 IP/ACG
- https://www.ncloud.com/charge/price/ko — 최종 요금 확인
- https://docs.docker.com/reference/cli/docker/container/run/ — env-file/bind/권한

실제 서버/Docker 준비/설치 점검/고정 메시지 수신은 위의 사용자 보고 범위만 확인했다.
거래일2026-11-20 첫 현금 기준선 일일 보고 수신은 사용자가 확인했다. 다음 거래일 체결·지속/중복·
재부팅 영속성·지속 메모리/디스크 여유·실제 복구는 미검증이다. Public CI에서는
운영 비밀/실제 전송을 사용하지 않는다. 개발 기본 주기는 매시간이며 최신 역할별 재개 지시를 따른다. 개발 예약은 운영 수집/주문
예약과 다르며 공개 출처 주간 탐색은 별도 미활성이다.


## 중지된 원본·복원본의 읽기 전용 내용 대조

검토 코드가 설치된 환경에서만 host_storage fingerprint를 사용할 수 있다. 이 코드의
main 병합은 기존 서버 이미지 배포가 아니다. 먼저 운영자가 Worker와 모든 다른 쓰기 작업을
실제로 중지·확인한 뒤, 별도 보존한 비공개 복원본도 쓰기 없이 검사한다. --worker-stopped는
운영자의 확인 선언일 뿐 프로세스 정지/잠금을 수행하거나 확인하는 옵션이 아니다.
운영 원장/Outbox/control을 삭제·초기화·덮어쓰거나 오래된 복원본에서 자동 재가동하지 않는다.

각 경로에서 같은 검토 버전으로 실행한다(아래는 경로 예시이며 실제 서버 명령 실행 결과가 아니다):

```bash
python -m astral_stock_agent.host_storage fingerprint --directory /private/offline-state --worker-stopped
```

원본과 복원본의 schema/content_sha256/files/bytes를 비교한다. 해시는 상대 경로·각 파일의
길이/내용을 포함하며 다른 절대 경로/inode에서도 같은 내용을 대조할 수 있다. 결과에 원문 가격/
보고/식별자/파일명은 출력하지 않지만 지문도 비공개로 취급한다. 0700/0600·소유자/링크 검사를
재사용하고 파일당1MB·전체10000파일/64MB 한도를 넘으면 중단한다. 한도 초과 때 파일을 삭제해
맞추지 않는다. WAL/SHM/journal·다른 Outbox 파일, 불완전 control은 자동 복구/정리하지 않는다.

두 번의 파일 읽기 사이에 관측된 변경·권한/파일 정체성 차이가 있으면 고정 오류로 중단한다.
동시 쓰기를 완전히 배제하는 잠금/원자적 live snapshot은 아니므로 활성 Worker에 사용하지 않는다.
동일 지문은 이 유한 파일들의 내용 동일성일 뿐 회계 정합성·신선한 백업·출처 진위·전체 원장 체인·
수신 확인·운영 복구/재부팅 성공의 증명이 아니다. writer_exclusion_verified/restore_verified/
accounting_verified/recipient_receipt_verified는 false다. 원본과 같아도 pending/sending/unknown은
운영자 전송 대조 전 자동 재전송하지 않으며 sent도 재전송하지 않는다. 명령은 복사/복원/삭제/
SQLite checkpoint·발송·Worker 시작을 수행하지 않는다. 실제 복구 검증과 재가동 판단은 별도다.


## 합성 별도 프로세스 복구 회귀의 범위

`tests/test_paper_process_recovery.py`는 운영 인증정보를 상속하지 않는 새 Python 프로세스마다
고정 합성 시세·가짜 전송기만 공급한다. 네트워크 audit hook과 실제 Telegram 전송기 거부를
함께 둔다. 최초 기준선→같은 거래일 재시작→중지된 합성 복사본 재시작→다음 시가 가상 체결→
동일 거래일 반복에서 수집/발송 횟수·원장과 원본/복사본 파일 바이트·모드를 대조한다.

가짜 전송기 내부에서 `os._exit`로 Python 정리/예외 처리를 건너뛴 종료도 검사한다. Outbox의
sending과 미완료 control을 지우지 않고 같은 날/다음 날·복사본의 모든 새 작업을 차단해야 한다.
불완전 control의 fingerprint 실패는 정상적인 차단이며 복구를 위해 초기화/삭제하라는 뜻이 아니다.

이는 합성 임시 파일·단일 호스트의 프로세스 경계 회귀다. 실제 전송/수신, 호스트 재부팅·전원
장애/fsync 하드웨어 보장·자동 백업의 신선도·운영 복구 성공이나 수동 재가동 승인 증거는 아니다.
실제 원장/시세/Outbox/control·저장 보고/해시는 이 테스트에서 열거나 변경하지 않는다.
