# Albatross 관리 서버

> 신규 설치와 개발은 [통합 저장소 `albatross-mgmt`](https://github.com/Albatross-1/albatross-mgmt)에서 진행합니다. 이 저장소에서는 통합 이전 소스와 릴리스를 확인할 수 있습니다.

Albatross는 VMware에 설치하는 관리 서버입니다. 팀원은 각자 VM에 같은 구성을 설치하고, 한 관리 웹에서 자신의 AWS 계정을 연결해 인프라를 구성하고 운영 현황을 확인합니다.

## 팀원 설치

### 1. VM에 관리 서버 설치

인터넷에 연결된 Ubuntu 24.04 또는 Rocky Linux 8/9 x86-64 VM을 준비합니다. 본인 SSH 키로 접속하고, `sudo`를 사용할 수 있는 일반 계정에서 실행합니다. Git과 Ansible이 없다면 운영체제에 맞춰 설치합니다.

- Ubuntu에서 `sudo apt-get update && sudo apt-get install -y git ansible-core`
- Rocky Linux에서 `sudo dnf install -y git ansible-core`

```sh
git clone https://github.com/Albatross-1/mgmt-docker.git
cd mgmt-docker
ansible-playbook -K ansible/install.yml
```

플레이북이 Docker와 필요한 도구를 설치하고, 고정된 DB·Terraform·Ansible 소스와 공개 GHCR 이미지를 받아 관리 서버를 시작합니다. 기본 설치에는 GitHub 토큰이 필요 없습니다. 사용한 이미지는 [팀 이미지 목록](images.team.env)에서 확인할 수 있습니다.

### 2. 관리 웹 접속

Windows PowerShell에서 본인 접속 정보로 SSH 포워딩을 열어 둡니다.

```powershell
ssh -N -o ExitOnForwardFailure=yes -L 127.0.0.1:8080:127.0.0.1:8080 -i "개인키_경로" "사용자@VM_IP"
```

[관리 화면](http://127.0.0.1:8080)에서 `albatross`로 로그인합니다. 처음 로그인할 때 쓸 비밀번호는 VM의 `mgmt-docker` 디렉터리에서 확인합니다.

```sh
cat ops/secrets/console-auth/initial-password
```

Windows의 8080 포트를 이미 쓰고 있다면 포워딩의 첫 번째 포트를 바꿉니다. 예를 들어 `127.0.0.1:18086:127.0.0.1:8080`을 사용하면 브라우저 주소는 `http://127.0.0.1:18086`입니다. 이 경우 VM의 `.env`에 `MGMT_AUTH_ORIGIN=http://127.0.0.1:18086`을 지정하고 설치 명령을 한 번 더 실행한 뒤 브라우저를 엽니다.

### 3. 내 AWS 계정 연결

홈, 운영 현황, AWS 비용 중 하나에서 **AWS 로그인**을 누릅니다. 일반 브라우저의 같은 탭에서 공식 AWS 로그인과 필요한 MFA를 마치면 인증 코드 복사 없이 Albatross로 돌아옵니다. 연결이 만료되면 같은 버튼으로 다시 로그인합니다.

AWS 로그인 기본 리전은 `us-east-1`이고, 기본 인벤토리와 실습 인프라는 서울(`ap-northeast-2`)의 `albatross-amazon`, `albatross-ubuntu`를 기준으로 합니다. 특정 AWS 계정만 연결할 VM은 `.env`에 `MGMT_TEAM_AWS_ACCOUNT_ID`를 지정합니다.

### 4. 같은 웹에서 AWS 인프라 구성

1. **운영 현황**에서 **Amazon Linux 2023** 또는 **Ubuntu 24.04**를 선택합니다. AWS 연결 후 새 스택은 실행 대상이 자동으로 준비됩니다.
2. **인프라 구성 → 계획 확인**을 눌러 선택한 스택과 리전, 생성될 리소스를 검토합니다. **승인하고 적용**을 누르면 백엔드가 연결 계정에서 Terraform을 실행합니다. 설치를 마친 뒤 이 과정은 관리 웹에서 진행합니다.
3. **인프라 구성 완료**가 표시되면 같은 화면의 **실행 기록**과 **AWS 구성도**에서 결과를 확인합니다.

스택당 EC2 5대와 NAT 게이트웨이, ALB 등을 사용하므로 AWS 요금이 발생합니다. 허용할 ALB 클라이언트 IP가 있으면 첫 AWS 연결 전에 `.env`에 `MGMT_TEAM_EDGE_IPV4_CIDRS`를 쉼표로 구분하여 지정합니다. 기본값은 문서 예제 주소만 허용합니다.

같은 프로젝트의 VPC가 이미 있으면 운영 현황에서 조회할 수 있습니다. 구성하려면 기존 Terraform state를 먼저 등록합니다. 기존 state 등록과 **서비스 가동·중지** 워커 설정은 [실습 스택 등록](TEAM-LIFECYCLE.md)을 참고합니다.

## 기존 팀 VM 업데이트

처음 설치한 `mgmt-docker` 디렉터리에서 Git과 설치 구성을 갱신합니다. 같은 VM의 관리 DB, 비밀번호와 Terraform state를 재사용합니다.

```sh
git pull --ff-only
ansible-playbook -K ansible/install.yml
```

이전 팀 설치에서 실행 대상을 준비한 뒤 **인프라 구성**이 계속 비활성화돼 있으면 [AWS 연결 화면](http://127.0.0.1:8080/setup/aws/)에서 **Terraform 실행 대상 준비**를 누르고 운영 현황을 다시 엽니다.

운영자용 구성과 배포 절차는 [운영 설정](OPERATIONS.md)을 참고합니다.

## 실습 중 문제가 생겼을 때

### AWS 인벤토리가 비어 있거나 인증 오류가 표시됩니다

인증 오류가 표시되면 관리 웹의 **AWS 로그인**으로 다시 연결합니다. 예전 CLI 설치를 사용 중이라면 VM에서 `aws sts get-caller-identity --profile albatross`로 세션을 확인하고, [AWS 프로필 연결 절차](TEAM-VMWARE.md#운영-이미지-선택과-배포)에 따라 관리 API에 다시 반영합니다. CLI 프로필에서 임시 자격 증명을 파일로 복사해 쓰는 구성에서는 CLI 로그인이 계속 유효해도 관리 API가 쓰는 복사본은 먼저 만료될 수 있습니다. AWS 로그인 캐시, 자격 증명 파일, VM별 설정은 로컬에 보관합니다.

개인 VM의 기존 CLI 설치에서 자동 갱신이 필요하면 로컬 타이머로 AWS CLI 프로필에서 만료 시각을 포함한 임시 자격 증명을 주기적으로 받아 두고, 관리 API와 Prometheus가 `credential_process`로 읽도록 구성할 수 있습니다. 이 방식은 개인 VM의 보완 설정입니다. 새 팀 설치에서는 관리 웹의 **AWS 로그인** 절차를 따릅니다. CLI 로그인 세션 자체가 만료되면 자동 갱신도 멈추므로 다시 로그인해야 합니다. [AWS 자격 증명 프로세스](https://docs.aws.amazon.com/sdkref/latest/guide/feature-process-credentials.html)

인벤토리 조회는 성공하지만 비어 있다면 연결한 AWS 계정과 리전, VPC의 `Project` 태그가 선택한 스택과 일치하는지 확인합니다. 이전 Compose 구성에서는 `AWS_REGION`과 `MGMT_AWS_PROJECT`도 확인합니다.

### 터미널에서 만든 Terraform 스택을 연결합니다

Amazon 스택을 CLI로 직접 만들 때는 Terraform 저장소의 [입력 예시](https://github.com/Albatross-1/mgmt-terraform-private/blob/309a201ef2178988f77b1062fdb82aa96796b0fd/amazon/terraform.tfvars.example)를 참고해 실제 작업 폴더에 `terraform.tfvars`를 준비합니다. AWS 계정 ID, 해당 리전의 AL2023 AMI, SSH 공개키, ALB 접속을 허용할 PC의 공인 IPv4(`/32`)를 본인 환경에 맞춥니다. 설치된 고정 Terraform 소스에 예시 파일이 없다면 링크의 예시를 사용합니다. 실제 `terraform.tfvars`와 `terraform.tfstate`는 각자 보관하고 Git에 올리지 않습니다.

기존 스택에서 웹의 **Terraform 파일** 창이 열리지 않으면 작업 폴더와 기존 state가 등록됐는지 확인합니다. 같은 state는 재사용하며, Terraform 파일이나 입력을 바꾸면 실행 대상의 구성 지문을 갱신합니다. [실행 대상 등록](TEAM-VMWARE.md#terraform-실행-연결)

### 예시 서비스 헬스 체크와 지표가 표시되지 않습니다

관리 서버의 [헬스 체크](http://127.0.0.1:8080/api/health)가 정상이어도 예시 서비스는 별도로 배포해야 합니다. EC2가 모두 SSM에 연결되고 Ansible 워커가 준비되면 **서비스 가동**을 실행합니다. 배포가 끝나면 ALB 웹·API 타깃의 헬스 상태와 Prometheus의 Telegraf 대상이 모두 정상인지 확인합니다. [호스트 워커와 SSM 연결](TEAM-LIFECYCLE.md#호스트-워커와-ssm-연결)

- FastAPI 초기화가 실패하면 API 노드의 `fastapi-prepare-db` 로그에서 DB 연결과 앱 설정 오류를 확인합니다. Vault의 초기 관리자 이메일은 앱이 허용하는 형식이어야 합니다.
- Nginx의 `/healthz`가 `503`이면 웹 루트의 `index.html`이 있고 Nginx가 상위 디렉터리를 통과해 읽을 수 있는지 확인합니다. 릴리스를 수동으로 압축 해제한 경우 공개 정적 파일과 디렉터리에 적용된 권한도 확인합니다.
- Prometheus가 EC2를 찾았는데 수집이 시간 초과되면 노드에서 Telegraf가 실행 중인지, 관리 VM에서 노드의 TCP `9273`에 도달할 수 있는지 확인합니다. [지표 수집 설정](OPERATIONS.md#인벤토리와-권한)

### 인프라 삭제 버튼이 잠기거나 삭제가 실패합니다

**서비스 중지**를 완료한 뒤 관리 화면이 중지 상태를 확인할 때까지 기다립니다. Terraform 실행이나 상태 확인이 잠금을 잡고 있으면 삭제 버튼이 잠시 비활성화될 수 있습니다. 삭제 전에 AWS 연결이 유효한지 확인하고, 삭제 계획에 표시되는 스택과 리소스를 검토합니다.

삭제가 실패하면 실행 기록과 AWS 콘솔에서 실제로 남은 리소스를 확인합니다. 일부만 삭제된 뒤 웹이 서비스 상태를 확인할 수 없다면 원래 Terraform 작업 폴더와 state로 돌아가, 같은 AWS 계정에서 새 `terraform plan -destroy`를 만들어 남은 대상만 정리합니다. 완료 후 Terraform state와 AWS에서 EC2, ALB, NAT Gateway, VPC 등이 제거됐는지 확인합니다.
