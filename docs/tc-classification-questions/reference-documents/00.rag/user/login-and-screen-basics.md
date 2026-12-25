# 로그인·메뉴·화면 공통 조작
```rag-meta
유형: 사용 절차
적용: nori-tc-ui-front 9fe69a75dcd3·nori-tc-ui-backend 985d17c604dd 소스 기준
확인일: 2026-12-25
담당: TC 문서 담당
```

## 로그인 화면에서 업무 화면으로 들어가기
```rag-meta
원천: nori-tc-ui-front/src/features/auth/components/LoginPage.tsx @ 9fe69a75dcd3 ; LoginPage L182~290
원천: nori-tc-ui-front/src/features/auth/hooks/useLogin.ts @ 9fe69a75dcd3 ; buildLoginSchema·useLogin L22~78
원천: nori-tc-ui-front/src/features/auth/api/auth.api.ts @ 9fe69a75dcd3 ; login L129~169
원천: nori-tc-ui-front/src/shared/lib/app-navigation.ts @ 9fe69a75dcd3 ; resolveLoginLandingRoute L146~170
원천: nori-tc-ui-backend/ui/adapter/tc-ui-web-adapter/src/main/java/com/nori/tc/ui/adapters/web/controller/AuthController.java @ 985d17c604dd ; login L96~139
원천: nori-tc-ui-front/src/i18n/locales/ko.json @ 9fe69a75dcd3 ; 로그인 문구 L12~22
원천: nori-tc-exec/docs/completion-report/07-user-manual.md @ f1d5e0a8e727 ; 2.1.1 절차 L68~73
```

1. 운영자가 안내한 TC 주소를 열고 「아이디」와 「비밀번호」를 입력한다. 아이디는 앞뒤 공백을 뺀 뒤 2자 이상, 비밀번호는 8자 이상이어야 로그인 요청을 보낸다.
2. 비밀번호 오른쪽 눈 모양 단추로 「비밀번호 표시」와 「비밀번호 숨김」을 전환한다.
3. 「로그인」을 누른다. 성공하면 좌측 메뉴 순서에서 계정이 접근할 수 있는 첫 화면으로 이동한다.

## 같은 브라우저에 아이디 기억시키기
```rag-meta
원천: nori-tc-ui-front/src/features/auth/components/LoginPage.tsx @ 9fe69a75dcd3 ; SAVED_USER_ID_KEY·handleSubmit L102~161
원천: nori-tc-ui-front/src/i18n/locales/ko.json @ 9fe69a75dcd3 ; 아이디 저장 L19~19
```

로그인 화면에서 「아이디 저장」을 켜고 「로그인」을 누르면 입력한 아이디의 앞뒤 공백을 제거해 이 브라우저에 저장한다. 로그인 성공 전에도 저장되며, 다음에 로그인 화면을 열면 아이디가 채워진다.

저장한 아이디를 지우려면 「아이디 저장」을 끄고 「로그인」을 누른다.

## 로그인 입력 오류와 인증이 풀린 화면 확인하기
```rag-meta
원천: nori-tc-ui-front/src/features/auth/hooks/useLogin.ts @ 9fe69a75dcd3 ; buildLoginSchema L22~33
원천: nori-tc-ui-front/src/features/auth/components/LoginPage.tsx @ 9fe69a75dcd3 ; LoginPage L200~298
원천: nori-tc-ui-front/src/app/RequireAuth.tsx @ 9fe69a75dcd3 ; RequireAuth L19~35
원천: nori-tc-ui-front/src/shared/lib/app-navigation.ts @ 9fe69a75dcd3 ; resolveLoginLandingRoute L161~170
원천: nori-tc-ui-front/src/app/RequirePermission.tsx @ 9fe69a75dcd3 ; RequirePermission L19~41
원천: nori-tc-ui-front/src/i18n/locales/ko.json @ 9fe69a75dcd3 ; 로그인 입력 검사 L833~836
원천: nori-tc-ui-front/src/i18n/locales/ko.json @ 9fe69a75dcd3 ; 권한 안내 L1104~1106
```

아이디나 비밀번호가 비었거나 최소 길이에 못 미치면 입력 칸 아래 안내를 보고 고친다. 서버가 로그인을 거부하면 로그인 화면에 오류 문구가 표시된다.

로그인하지 않았거나 현재 사용자 인증을 확인하지 못하면 보호된 업무 화면 대신 로그인 화면으로 이동한다. 다시 로그인한다.

로그인 후 「접근 권한이 없습니다」가 보이면 운영 관리자에게 사용할 화면의 접근 권한을 요청한다.

## 아이디나 비밀번호를 잊었을 때 요청하기
```rag-meta
원천: nori-tc-ui-front/src/features/auth/components/LoginPage.tsx @ 9fe69a75dcd3 ; RecoveryModal L23~99
원천: nori-tc-ui-front/src/features/auth/components/LoginPage.tsx @ 9fe69a75dcd3 ; Escape 처리 L129~145
원천: nori-tc-exec/docs/completion-report/07-user-manual.md @ f1d5e0a8e727 ; 2.2 아이디·비밀번호 찾기 L103~140
```

아이디를 잊었거나 비밀번호 초기화가 필요하면 운영 관리자에게 요청한다. 로그인 화면의 「아이디 찾기」·「비밀번호 찾기」는 입력을 서버로 보내는 기능이 연결되어 있지 않다.

찾기 대화상자를 닫으려면 「확인」·「취소」 또는 Esc를 누른다.

## 사용을 끝내고 로그아웃하기
```rag-meta
원천: nori-tc-ui-front/src/shared/components/AppTopBar.tsx @ 9fe69a75dcd3 ; handleLogout·로그아웃 단추 L46~120
원천: nori-tc-ui-front/src/shared/components/AppShellPage.tsx @ 9fe69a75dcd3 ; 서버 로그아웃·프로필 조립 L22~40
원천: nori-tc-ui-front/src/features/auth/api/auth.api.ts @ 9fe69a75dcd3 ; logout L176~218
원천: nori-tc-ui-backend/ui/adapter/tc-ui-web-adapter/src/main/java/com/nori/tc/ui/adapters/web/controller/AuthController.java @ 985d17c604dd ; logout L152~201
원천: nori-tc-ui-front/src/i18n/locales/ko.json @ 9fe69a75dcd3 ; 로그아웃 L2~3
```

화면 오른쪽 위 「로그아웃」을 누른다. 처리 중에는 로그아웃 단추에 회전 표시가 나타나고 다시 누를 수 없다.

서버 요청의 성공 여부와 관계없이 브라우저의 조회 캐시·배포 임시 선택·보안 토큰을 정리하고 로그인 화면으로 이동한다. 서버 로그아웃 요청이 실패해도 화면에 오류 문구 없이 로그인 화면으로 이동한다.

## 사용자 정보 수정에서 기본 정보 저장하기
```rag-meta
원천: nori-tc-ui-front/src/shared/components/AppTopBar.tsx @ 9fe69a75dcd3 ; 프로필 열기 L111~120
원천: nori-tc-ui-front/src/features/profile/components/UserProfileModal.tsx @ 9fe69a75dcd3 ; handleSaveProfile·프로필 입력 L129~153
원천: nori-tc-ui-front/src/features/profile/components/UserProfileModal.tsx @ 9fe69a75dcd3 ; 취소·Esc L53~119
원천: nori-tc-ui-front/src/features/profile/components/UserProfileModal.tsx @ 9fe69a75dcd3 ; 대문자 렌더·저장 단추 L216~334
원천: nori-tc-ui-front/src/features/user/api/user.api.ts @ 9fe69a75dcd3 ; getUserDetail L91~105
원천: nori-tc-ui-front/src/features/user/api/user.api.ts @ 9fe69a75dcd3 ; updateUser L185~203
원천: nori-tc-ui-backend/ui/adapter/tc-ui-web-adapter/src/main/java/com/nori/tc/ui/adapters/web/dto/request/UserUpsertRequest.java @ 985d17c604dd ; UserUpsertRequest L32~56
원천: nori-tc-ui-backend/ui/adapter/tc-ui-web-adapter/src/main/java/com/nori/tc/ui/adapters/web/controller/UserController.java @ 985d17c604dd ; update L142~154
원천: nori-tc-ui-front/src/i18n/locales/ko.json @ 9fe69a75dcd3 ; 프로필 문구 L845~858
원천: nori-tc-ui-front/src/features/profile/components/UserProfileModal.tsx @ 9fe69a75dcd3 ; 조회한 부서 값 L74~83
원천: nori-tc-ui-front/src/features/user/components/UserUpsertModal.tsx @ 9fe69a75dcd3 ; 부서 저장·입력 L118~171
원천: nori-tc-ui-front/src/features/user/components/UserUpsertModal.tsx @ 9fe69a75dcd3 ; 부서 입력 L203~211
원천: nori-tc-ui-front/src/i18n/locales/ko.json @ 9fe69a75dcd3 ; 부서 문구 L893~893
원천: nori-tc-ui-front/src/features/user-management/components/UserManagementPage.tsx @ 9fe69a75dcd3 ; 사용자 관리 화면 연결 L12~15
원천: nori-tc-ui-front/src/features/user/components/UserAdminPanel.tsx @ 9fe69a75dcd3 ; 사용자 수정 창 L99~105
원천: nori-tc-ui-front/src/i18n/locales/ko.json @ 9fe69a75dcd3 ; 사용자·그룹 메뉴 L1103~1103
원천: nori-tc-ui-backend/ui/adapter/tc-ui-web-adapter/src/main/java/com/nori/tc/ui/adapters/web/security/UiSecurityConfig.java @ 985d17c604dd ; 요청 인가 L142~143
원천: nori-tc-ui-backend/ui/adapter/tc-ui-web-adapter/src/main/java/com/nori/tc/ui/adapters/web/security/UiApiPermissionCache.java @ 985d17c604dd ; isAuthorized L142~174
원천: nori-tc-ui-backend/ui/adapter/tc-ui-web-adapter/src/main/java/com/nori/tc/ui/adapters/web/security/UiApiPermissionCache.java @ 985d17c604dd ; 경로·메서드 검사 L224~258
원천: nori-tc-exec/docs/scripts/manual-permission-catalog.json @ f1d5e0a8e727 ; 사용자 API 기본 권한 L267~295
원천: nori-tc-exec/docs/db_table/sample_data/postgres_insert_sample_data.sql @ f1d5e0a8e727 ; USER_INFO_WRITE 초기 데이터 L786~786
```

저장소 기본 권한 기준으로 사용자 관리 API 조회에는 USER_READ·USER_INFO_WRITE·USER_WRITE 중 하나, 저장에는 USER_INFO_WRITE·USER_WRITE 중 하나가 필요하다.

1. 오른쪽 위 사람 모양의 「사용자 프로필 열기」를 눌러 「사용자 정보 수정」을 연다.
2. 「COMPANY」·「USER_NAME」·「EMAIL」을 고친다. 회사·이름·이메일·부서는 서버 필수값이며 이메일 형식도 검사한다. 「USER_ID」와 부서는 여기서 고칠 수 없다.
3. 아래쪽 「저장하기」를 누른다. 저장이 성공하면 대화상자가 닫힌다. 실패하면 대화상자 안의 오류 문구를 확인한다.

부서가 비어 저장이 거부되면 운영 관리자에게 「사용자·그룹」의 「부서」를 채워 달라고 요청한다.

저장 중이 아닐 때 「취소」나 Esc로 닫을 수 있다. 권한 거부 시 운영 관리자에게 권한을 요청한다.

## 프로필에서 새 비밀번호 적용하기
```rag-meta
원천: nori-tc-ui-front/src/features/profile/components/UserProfileModal.tsx @ 9fe69a75dcd3 ; handleResetPassword L156~182
원천: nori-tc-ui-front/src/features/profile/components/UserProfileModal.tsx @ 9fe69a75dcd3 ; 비밀번호 단추 L255~287
원천: nori-tc-ui-backend/ui/adapter/tc-ui-web-adapter/src/main/java/com/nori/tc/ui/adapters/web/security/PasswordPolicyValidator.java @ 985d17c604dd ; validate L22~46
원천: nori-tc-ui-backend/ui/adapter/tc-ui-web-adapter/src/main/java/com/nori/tc/ui/adapters/web/security/UiPasswordPolicyService.java @ 985d17c604dd ; REUSE_HISTORY_LIMIT·encodeChangedPassword L21~75
원천: nori-tc-ui-front/src/features/user/api/user.api.ts @ 9fe69a75dcd3 ; resetPassword L231~253
원천: nori-tc-ui-backend/ui/adapter/tc-ui-web-adapter/src/main/java/com/nori/tc/ui/adapters/web/application/admin/UserAdminFacade.java @ 985d17c604dd ; resetPassword L143~153
원천: nori-tc-ui-front/src/i18n/locales/ko.json @ 9fe69a75dcd3 ; 비밀번호 문구 L847~858
원천: nori-tc-ui-backend/ui/adapter/tc-ui-web-adapter/src/main/java/com/nori/tc/ui/adapters/web/security/UiSecurityConfig.java @ 985d17c604dd ; 요청 인가 L142~143
원천: nori-tc-ui-backend/ui/adapter/tc-ui-web-adapter/src/main/java/com/nori/tc/ui/adapters/web/security/UiApiPermissionCache.java @ 985d17c604dd ; isAuthorized L142~174
원천: nori-tc-ui-backend/ui/adapter/tc-ui-web-adapter/src/main/java/com/nori/tc/ui/adapters/web/security/UiApiPermissionCache.java @ 985d17c604dd ; 경로·메서드 검사 L224~258
원천: nori-tc-exec/docs/scripts/manual-permission-catalog.json @ f1d5e0a8e727 ; 사용자 API 기본 권한 L267~295
```

저장소의 기본 권한 데이터 기준으로 USER_INFO_WRITE·USER_WRITE 중 하나가 있어야 프로필에서 비밀번호를 바꿀 수 있다.

1. 「사용자 정보 수정」의 「PASSWORD」 오른쪽 「변경하기」를 누른다. 입력 칸이 활성화되고 오른쪽 단추가 「저장하기」로 바뀐다.
2. 새 비밀번호를 10~128자로 입력한다. 공백 없이 소문자·대문자·숫자·특수문자 중 3종 이상을 포함하고 최근 5회 내 사용한 비밀번호는 피한다.
3. 「PASSWORD」 오른쪽 「저장하기」를 누른다. 성공하면 「비밀번호가 변경되었습니다.」가 나타나고 비밀번호 입력 상태가 닫힌다.

화면은 앞뒤 공백을 제거한 뒤 8자 이상인지만 먼저 검사한다. 8~9자는 서버가 거부한다. 비밀번호 정책 위반이면 표시된 조건에 맞춰 다시 입력한다.

권한 거부이면 운영 관리자에게 비밀번호 변경이나 권한 부여를 요청한다.

## 화면 언어와 밝기 바꾸기
```rag-meta
원천: nori-tc-ui-front/src/i18n/LanguageToggle.tsx @ 9fe69a75dcd3 ; LanguageToggle L33~79
원천: nori-tc-ui-front/src/features/auth/components/LoginPage.tsx @ 9fe69a75dcd3 ; 로그인 화면 언어 단추 L302~305
원천: nori-tc-ui-front/src/i18n/languages.ts @ 9fe69a75dcd3 ; LANGUAGES L5~9
원천: nori-tc-ui-front/src/i18n/index.ts @ 9fe69a75dcd3 ; 언어 저장 L17~29
원천: nori-tc-ui-front/src/shared/components/ThemeToggle.tsx @ 9fe69a75dcd3 ; ThemeToggle L9~25
원천: nori-tc-ui-front/src/shared/stores/theme.store.ts @ 9fe69a75dcd3 ; toggleTheme L38~52
원천: nori-tc-ui-front/src/i18n/locales/ko.json @ 9fe69a75dcd3 ; 언어·테마 문구 L4~9
```

상단바의 지구 모양 「언어 전환」을 눌러 「한국어」·「English」·「Tiếng Việt」 중 하나를 고른다. 로그인 화면에서는 카드 아래쪽의 언어 단추를 쓴다. 선택한 언어는 이 브라우저에 저장된다.

상단바의 「다크 모드로 전환」 또는 「라이트 모드로 전환」 단추를 눌러 밝기를 바꾼다. 선택한 밝기도 이 브라우저에 저장된다.

## 상단바에서 조회할 라인 고르기
```rag-meta
원천: nori-tc-ui-front/src/shared/components/LineScopeSelector.tsx @ 9fe69a75dcd3 ; LineScopeSelector L19~114
원천: nori-tc-ui-front/src/shared/api/line.api.ts @ 9fe69a75dcd3 ; getLineList L22~30
원천: nori-tc-ui-backend/ui/adapter/tc-ui-web-adapter/src/main/java/com/nori/tc/ui/adapters/web/controller/LineController.java @ 985d17c604dd ; list L38~43
원천: nori-tc-ui-front/src/features/eqp/components/EqpPage.tsx @ 9fe69a75dcd3 ; 라인별 설비 필터 L151~155
원천: nori-tc-ui-front/src/features/eqp/components/EqpPage.tsx @ 9fe69a75dcd3 ; eqpItems L241~244
원천: nori-tc-ui-front/src/features/live-map/components/LiveMapPage.tsx @ 9fe69a75dcd3 ; 라인별 설비 필터 L105~140
원천: nori-tc-ui-front/src/i18n/locales/ko.json @ 9fe69a75dcd3 ; 라인 단추 L11~11
원천: nori-tc-ui-front/src/shared/hooks/useLineList.ts @ 9fe69a75dcd3 ; useLineList L12~17
원천: nori-tc-ui-backend/ui/adapter/tc-ui-web-adapter/src/main/java/com/nori/tc/ui/adapters/web/security/UiSecurityConfig.java @ 985d17c604dd ; 요청 인가 L142~143
원천: nori-tc-ui-backend/ui/adapter/tc-ui-web-adapter/src/main/java/com/nori/tc/ui/adapters/web/security/UiApiPermissionCache.java @ 985d17c604dd ; isAuthorized L142~174
원천: nori-tc-exec/docs/scripts/manual-permission-catalog.json @ f1d5e0a8e727 ; 라인 조회 기본 권한 L150~158
```

저장소 기본 권한 데이터 기준으로 라인 목록 조회에는 LINE_READ가 필요하다.

상단바의 「라인 스코프 선택」을 누르고 조회할 라인을 고른다. 고른 라인 이름이 단추에 표시된다. 설비 목록과 Live-Map은 선택한 라인 소속 설비로 범위를 좁힌다.

라인 목록을 받은 뒤 선택값이 없거나 목록에 없는 값이면 목록의 첫 라인을 선택한다. 목록 데이터가 없는 상태에서 조회가 거부되면 단추의 라인 이름과 선택 목록이 비어 있고, 권한 오류 문구는 단추에 표시되지 않는다.

권한이 없어 라인 목록 조회가 거부되면 운영 관리자에게 조회 권한을 요청한다. 라인 선택에 문제가 계속되면 화면과 발생 시각을 운영 담당자에게 전달한다.

## 좌측 메뉴에서 원하는 업무 찾기
```rag-meta
원천: nori-tc-ui-front/src/shared/lib/app-navigation.ts @ 9fe69a75dcd3 ; APP_NAVIGATION_GROUPS·resolveVisibleAppNavigationGroups L59~152
원천: nori-tc-ui-front/src/shared/components/AppLnbSidebar.tsx @ 9fe69a75dcd3 ; 메뉴 렌더 L281~312
원천: nori-tc-ui-front/src/i18n/locales/ko.json @ 9fe69a75dcd3 ; 메뉴 표시 문구 L1091~1103
```

좌측 메뉴에서 그룹 이름을 눌러 접거나 편 뒤 항목을 눌러 화면을 연다. 메뉴 순서는 다음과 같으며 조회 권한이 있는 항목만 보인다. 보이는 항목이 없는 그룹은 숨겨진다.

| 그룹 | 열 수 있는 화면 |
|---|---|
| 모니터링 | Live-Map·처리실패 |
| 설비 | 설비 |
| 모델 | SECS·Socket·PLC |
| 적용 | 배포 |
| 시스템 | 사용자·그룹 |

## 메뉴를 좁히고 현재 위치 확인하기
```rag-meta
원천: nori-tc-ui-front/src/shared/components/AppLnbSidebar.tsx @ 9fe69a75dcd3 ; 메뉴 접기·그룹 아이콘 L230~277
원천: nori-tc-ui-front/src/shared/components/AppTopBar.tsx @ 9fe69a75dcd3 ; 현재 위치·모바일 메뉴 L70~87
원천: nori-tc-ui-front/src/shared/lib/app-navigation.ts @ 9fe69a75dcd3 ; resolveAppNavigationLocation L188~197
원천: nori-tc-ui-front/src/shared/layout/PageLocation.tsx @ 9fe69a75dcd3 ; PageLocation L20~51
원천: nori-tc-ui-front/src/i18n/locales/ko.json @ 9fe69a75dcd3 ; 메뉴 단추 L1087~1089
```

좌측 로고 오른쪽 「메뉴 접기」를 누르면 그룹 아이콘만 남는다. 아이콘에 마우스를 올리거나 아이콘을 누르면 옆으로 하위 메뉴가 열린다. 「메뉴 펼치기」를 누르면 넓은 메뉴로 돌아간다.

상단바의 Home › 그룹 › 화면 표시로 현재 위치를 확인한다. 메뉴에 없는 화면에서는 위치 표시를 생략한다. 좁은 화면에서는 상단바의 「메뉴 열기」로 좌측 메뉴를 연다.

## 예전 즐겨찾기 주소로 화면 열기
```rag-meta
원천: nori-tc-ui-front/src/app/Router.tsx @ 9fe69a75dcd3 ; 예전 경로 이동 L112~126
원천: nori-tc-ui-front/src/app/Router.tsx @ 9fe69a75dcd3 ; 현재 화면 인증·권한 검사 L82~109
```

예전 주소를 열면 아래 화면으로 이동한다. 이동한 화면에도 로그인과 조회 권한 검사가 적용된다.

| 예전 화면 주소 | 현재 화면 주소 |
|---|---|
| /dlq/dashboard·/dlq/gateway·/dlq/business·/dlq/quarantine·/dlq/repair-task | /dlq |
| /eqp/business·/eqp/gateway | /eqp |
| /eqp/live-map | /live-map |
| /model | /model/secs |
| /deploy/register·/deploy/deploy·/deploy/history | /deploy |
| /user/users·/user/groups | /user |

## 표에서 셀 범위를 골라 복사하기
```rag-meta
원천: nori-tc-ui-front/src/shared/components/SelectableTable/SelectableTable.tsx @ 9fe69a75dcd3 ; buildTsv L83~101
원천: nori-tc-ui-front/src/shared/components/SelectableTable/SelectableTable.tsx @ 9fe69a75dcd3 ; isNativeInteractiveTarget L69~81
원천: nori-tc-ui-front/src/shared/components/SelectableTable/SelectableTable.tsx @ 9fe69a75dcd3 ; 선택·복사 L226~259
원천: nori-tc-ui-front/src/shared/components/SelectableTable/SelectableTable.tsx @ 9fe69a75dcd3 ; 셀 선택 표시 L443~473
원천: nori-tc-ui-front/src/shared/hooks/useGridRangeSelection.ts @ 9fe69a75dcd3 ; normalizeRange·범위 선택 L18~91
```

1. 공통 표의 셀을 누르고 끌어 사각형 범위를 선택한다. 선택 범위는 셀의 테두리와 배경으로 확인한다.
2. Ctrl+C를 누른다. 열은 탭, 행은 줄바꿈으로 나누어 복사하므로 스프레드시트에 붙여 넣을 수 있다.

셀 안의 입력 상자나 단추를 조작할 때는 셀 범위 선택 대신 입력 요소의 기본 동작이 적용된다.

## 표마다 다른 편집·붙여넣기·행 메뉴 쓰기
```rag-meta
원천: nori-tc-ui-front/src/shared/components/SelectableTable/SelectableTable.tsx @ 9fe69a75dcd3 ; 편집·붙여넣기·Esc L262~306
원천: nori-tc-ui-front/src/shared/components/SelectableTable/SelectableTable.tsx @ 9fe69a75dcd3 ; 편집 가능 셀 L443~445
원천: nori-tc-ui-front/src/features/model/components/ModelDetailPanel.tsx @ 9fe69a75dcd3 ; 읽기 전용 판정 L226~232
원천: nori-tc-ui-front/src/features/model/components/ModelDetailPanel.tsx @ 9fe69a75dcd3 ; 상세 표 L1080~1110
원천: nori-tc-ui-front/src/features/eqp/components/EqpParamTable.tsx @ 9fe69a75dcd3 ; 편집 입력 L46~105
원천: nori-tc-ui-front/src/features/eqp/components/EqpPage.tsx @ 9fe69a75dcd3 ; Check Out·파라미터 표 L1326~1392
원천: nori-tc-ui-front/src/features/eqp/components/EqpInfoTable.tsx @ 9fe69a75dcd3 ; 행 메뉴 L240~260
```

모델 상세 표의 편집 가능한 셀은 두 번 눌러 입력 상태로 바꾼다. Ctrl+V는 선택을 시작한 셀에서부터 편집 가능한 칸에만 붙인다. 읽기 전용인 칸은 바뀌지 않는다. Esc는 셀 편집을 끝내며, 편집 중이 아니면 범위 선택을 해제한다.

설비 파라미터 표는 「Check Out」을 누른 편집 상태에서 셀이 바로 입력 상자로 나타난다.

행 메뉴가 있는 표에서는 행을 마우스 오른쪽 단추로 눌러 실행할 작업을 고른다.

## 목록 검색과 쪽 이동으로 자료 찾기
```rag-meta
원천: nori-tc-ui-front/src/features/eqp/components/EqpSidebar.tsx @ 9fe69a75dcd3 ; 검색어 상태·필터 L92~125
원천: nori-tc-ui-front/src/shared/layout/PagePagination.tsx @ 9fe69a75dcd3 ; PagePagination L60~158
원천: nori-tc-ui-front/src/shared/components/SelectableTable/SelectableTable.tsx @ 9fe69a75dcd3 ; 정렬·너비 기본값 L171~179
원천: nori-tc-exec/docs/completion-report/07-user-manual.md @ f1d5e0a8e727 ; 3.3 표 공통 조작 L351~389
```

검색 칸이 있는 목록에서는 검색어를 입력해 표시 대상을 좁힌다. 예를 들어 설비 좌측 목록은 입력한 검색어로 목록을 걸러낸다. 결과가 없으면 검색어를 줄이거나 지운다.

쪽 이동 도구가 있는 표에서는 아래쪽 쪽 번호·앞뒤 화살표·쪽당 건수 선택을 사용한다. 현재 표시 범위와 전체 건수도 표 아래에서 확인한다.

업무 화면의 공통 표는 열 제목을 눌러 정렬하거나 열 경계를 끌어 너비를 바꾸는 기능을 켜 두지 않았다.

## 표가 비었거나 자료를 불러오는 중일 때 보기
```rag-meta
원천: nori-tc-ui-front/src/shared/components/SelectableTable/SelectableTable.tsx @ 9fe69a75dcd3 ; 로딩·빈 표 L398~420
원천: nori-tc-ui-front/src/shared/components/SelectableTable/SelectableTable.tsx @ 9fe69a75dcd3 ; 로딩·빈 표 분기 L570~581
원천: nori-tc-ui-front/src/features/dlq/components/DlqTableShell.tsx @ 9fe69a75dcd3 ; 오류·검색 결과 L88~151
원천: nori-tc-ui-front/src/i18n/locales/ko.json @ 9fe69a75dcd3 ; 목록 문구 L131~137
원천: nori-tc-ui-front/src/i18n/locales/ko.json @ 9fe69a75dcd3 ; 빈 표 L474~475
```

공통 표가 처음 자료를 불러올 때는 열 구성을 유지한 회색 뼈대 행이 나타난다. 조회가 끝나고 행이 없으면 빈 목록 안내가 나타난다. 기본 문구는 「표시할 데이터가 없습니다.」이며 화면마다 문구가 다를 수 있다.

처리실패 목록의 「검색 결과가 없습니다.」는 검색어를 조정해 확인한다. 조회 실패 때는 서버 오류 문구 또는 「목록을 조회하지 못했습니다.」가 나타난다. 오류 문구 아래 「재시도」나 상단 「새로고침」을 눌러 다시 조회한다.

## 설비 명령의 진행과 결과 대화상자 확인하기
```rag-meta
원천: nori-tc-ui-front/src/features/eqp/components/EqpOperationProgress.tsx @ 9fe69a75dcd3 ; EqpOperationProgress L31~50
원천: nori-tc-ui-front/src/features/eqp/components/EqpOperationResultDialog.tsx @ 9fe69a75dcd3 ; EqpOperationResultDialog L81~131
원천: nori-tc-ui-front/src/features/eqp/components/EqpOperationResultBody.tsx @ 9fe69a75dcd3 ; EqpOperationResultBody L20~44
원천: nori-tc-ui-front/src/features/eqp/hooks/useEqpLifecycleCommands.ts @ 9fe69a75dcd3 ; recheckLifecycleOperation L360~380
원천: nori-tc-ui-front/src/shared/api/operation.api.ts @ 9fe69a75dcd3 ; getOperationStatus L18~51
원천: nori-tc-ui-backend/ui/adapter/tc-ui-web-adapter/src/main/java/com/nori/tc/ui/adapters/web/controller/AsyncResultController.java @ 985d17c604dd ; getResult L65~107
원천: nori-tc-ui-front/src/i18n/locales/ko.json @ 9fe69a75dcd3 ; 작업 결과 문구 L1110~1118
```

설비 명령을 실행한 뒤에는 대화상자의 진행 문장과 결과를 확인한다. 결과에는 「PASS」·「FAIL」·「복구 필요」·「확인 지연」이 표시된다. 「확인」은 결과 대화상자를 닫는다.

「확인 지연」이고 「작업 ID」가 있으면 「다시 조회」가 나타난다. 「다시 조회」를 눌러 같은 작업의 결과를 다시 읽는다.

실패나 복구 필요 안내가 계속되면 설비 ID·실행한 명령·발생 시각·결과 문구와 화면에 표시된 「작업 ID」를 운영 담당자에게 전달한다.

## 화면 자체를 표시하지 못했을 때 새로고침하기
```rag-meta
원천: nori-tc-ui-front/src/shared/components/ErrorBoundary.tsx @ 9fe69a75dcd3 ; render L35~55
원천: nori-tc-ui-front/src/i18n/locales/ko.json @ 9fe69a75dcd3 ; 화면 오류 문구 L477~479
원천: nori-tc-exec/docs/completion-report/07-user-manual.md @ f1d5e0a8e727 ; 3.4.4 오류와 대처 L435~442
```

「화면을 표시하지 못했습니다.」가 나타나면 안내 아래 「새로고침」을 누른다. 같은 화면에서 다시 발생하면 화면 이름·발생 시각·직전에 한 조작·표시 문구를 운영 담당자에게 전달한다.

## AI 대화창에서 설비 ID와 기간을 적어 질문하기
```rag-meta
원천: nori-ai-integration/front/src/widget.tsx @ a790f1af281a ; 대화창 여는 단추 L32~42
원천: nori-ai-integration/front/src/styles.css @ a790f1af281a ; 단추 위치·이름 표시 L3~15
원천: nori-tc-ui-front/src/app/App.tsx @ bb6bf67849cb ; TC 화면의 대화창 L3~5
원천: nori-ai-integration/front/src/conversation.tsx @ a790f1af281a ; 질문 칸·보내기 L976~986
원천: nori-ai-broker/config/systems/tc.yaml @ cec39520634c ; 통신 로그·처리실패·장애 조사 기간 L88~123
원천: nori-ai-broker/src/nori_ai_broker/execution.py @ cec39520634c ; 되묻는 문구 L45 L1561~1567
원천: nori-ai-broker/src/nori_ai_broker/understanding/slot_period.py @ cec39520634c ; 끝을 말하지 않은 기간·기간 상한 L308~321 L1034~1038
원천: nori-ai-broker/src/nori_ai_broker/understanding/time_parse.py @ cec39520634c ; 시간대 읽기 L234~237
원천: nori-ai-integration/front/src/api.ts @ a790f1af281a ; PC 시간대 전달 L199~208
```

한 메시지에 설비 ID, 보려는 내용, 시작 날짜·시각과 끝 날짜·시각을 함께 적는다. 예: 설비 ID 뒤에 「통신 로그를 12월 3일 09시부터 10시까지 보여 줘」라고 쓴다.

화면 오른쪽 아래 「AI 대화 열기」를 누르고 「질문을 입력해 주세요」 칸에 적는다. Enter나 「보내기」로 보낸다. 설비나 날짜만 따로 넣는 칸은 없다.

통신 로그·처리실패 메시지·설비 장애 원인은 기간을 꼭 적는다. 한 번에 31일까지 조회한다. 시간대를 적지 않은 시각은 사용 중인 PC의 시간대로 읽는다.

설비나 기간을 알 수 없으면 「확인할 대상, 기간 또는 원하는 항목을 구체적으로 알려 주세요.」라고 되묻는다.

## AI 답의 근거 문서를 열어 확인하기
```rag-meta
원천: nori-ai-integration/front/src/conversation.tsx @ a790f1af281a ; 참고 자료 펼치기·접기 L772~818
원천: nori-ai-integration/front/src/conversation.tsx @ a790f1af281a ; 참고 자료 목록·권한 문구 L829~858
원천: nori-ai-broker/src/nori_ai_broker/answers.py @ cec39520634c ; 문서 근거의 제목·본문 L2032~2060
원천: nori-ai-broker/src/nori_ai_broker/evidence.py @ cec39520634c ; 저장된 근거 읽기 L8~33
```

답변 아래 참고 자료 목록에서 번호가 붙은 항목을 누르면 그 자리에 근거 글이 펼쳐진다. 다시 누르면 접힌다. 여러 항목을 함께 펼칠 수 있다.

문서 근거는 「[1] 문서 제목 > 절 제목」 모양으로 나온다. 제목이 저장되지 않은 항목은 「출처」로 나온다.

펼친 글은 답변에 쓴 문서 부분이다. 문서 전체를 새 창으로 열지는 않는다.

근거를 읽을 권한이 없으면 근거 글은 나오지 않고 답변 자리에 「결과를 읽을 권한이 없습니다.」가 나온다.

## AI 답의 기록 시각이 질문한 기간에 드는지 확인하기
```rag-meta
원천: nori-ai-integration/front/src/conversation.tsx @ a790f1af281a ; 참고 자료 본문 표시 L846~857
원천: nori-ai-broker/src/nori_ai_broker/answers.py @ cec39520634c ; 답변의 한국 시각 L212~214
원천: nori-ai-broker/src/nori_ai_broker/answers.py @ cec39520634c ; 근거의 원본 시각 L224~234 L288~293
원천: nori-ai-broker/src/nori_ai_broker/answers.py @ cec39520634c ; 근거의 조회 기간·기록 L730~753
```

답변 아래 참고 자료에서 「업무 조회」로 시작하는 항목을 펼친다. 첫 줄의 조회 기간과 각 기록의 시각을 질문한 시작·끝 시각과 비교한다. 조회 기간의 끝 시각은 범위에 들지 않는다.

펼친 근거에서 끝에 Z가 붙은 시각은 세계 표준시(UTC)다. 9시간을 더하면 한국 시각이다. 답변의 조회 결과에 적힌 시각은 이미 한국 시각이다.

근거에 시각이나 시간대가 없으면 질문한 기간에 드는지 확인할 수 없다.

## AI 답이 틀렸을 때 의견 남기기
```rag-meta
원천: nori-ai-integration/front/src/feedback.tsx @ a790f1af281a ; 의견 칸·단추·접수 문구 L25~40
원천: nori-ai-integration/front/src/readable.tsx @ a790f1af281a ; 상태 이름 L9~15
원천: nori-ai-integration/front/src/conversation.tsx @ a790f1af281a ; 의견 보내기·길이 제한 L429~447
원천: nori-ai-broker/src/nori_ai_broker/review.py @ cec39520634c ; 의견 저장·검토 대기 L103~138
```

1. 해당 답변 아래 「의견 남기기」를 펼친다.
2. 「지적」 칸에 답변과 실제 화면이 다른 부분을 적는다. 2000자까지 적을 수 있다.
3. 「도움이 안 됨」을 누른다. 「접수되었습니다.」와 「검토 대기」가 나오면 저장된 것이다.

의견을 남겨도 그 답변이 바로 고쳐지지는 않는다. 검토 권한이 있는 사람이 확인하고 조치한다. 의견을 고쳐 다시 보내면 다시 검토 대기가 된다.

## AI 대화 목록에서 이전 답변과 출처 열기
```rag-meta
원천: nori-ai-integration/front/src/conversation.tsx @ a790f1af281a ; 대화 불러오기 L549~595
원천: nori-ai-integration/front/src/conversation.tsx @ a790f1af281a ; 다음 목록 자동 조회 L903~916
원천: nori-ai-integration/front/src/conversation.tsx @ a790f1af281a ; 대화 목록·새로고침 L918~949
원천: nori-ai-integration/front/src/conversation.tsx @ a790f1af281a ; 참고 자료 목록 L846~858
원천: nori-ai-broker/src/nori_ai_broker/conversations.py @ cec39520634c ; 본인 대화·최근 순서 L41~50
```

1. AI 대화창 위쪽의 「목록 열기」를 눌러 「대화 목록」을 연다. 본인의 대화가 최근 것부터 나온다.
2. 대화 제목을 누르면 이전 질문과 답변이 열린다. 질문을 처리하는 동안에는 다른 대화를 열 수 없다.
3. 답변 아래 참고 자료에서 번호가 붙은 항목을 누르면 출처가 펼쳐진다.

목록을 아래로 내리면 더 오래된 대화를 불러온다. 목록이 최신이 아니면 「목록·상세 새로고침」을 누른다.

## AI 검토 탭에서 오답 의견이 접수된 답변 찾기
```rag-meta
원천: nori-ai-integration/front/src/conversation.tsx @ a790f1af281a ; 검토 단추·목록 L953~956 L930~931
원천: nori-ai-integration/front/src/conversation.tsx @ a790f1af281a ; 검토 목록 조회 L483~509
원천: nori-ai-integration/front/src/review.tsx @ a790f1af281a ; 검토 상태·목록·다음 쪽 L119~136
원천: nori-ai-integration/front/src/review.tsx @ a790f1af281a ; 처음 상태·검토 상세 L21 L205~217
원천: nori-tc-ui-backend/ui/starter/tc-ui-backend-starter/src/main/resources/application.properties @ bc4260ccff35 ; 검토 권한 L5
원천: nori-ai-broker/src/nori_ai_broker/review.py @ cec39520634c ; 자료 권한에 따른 목록 L155~199
```

1. AI 대화창 위쪽의 「검토」를 누른다. AI_REVIEW 권한이 있어야 보인다.
2. 「검토 목록」의 「검토 상태」를 「검토 대기」로 고른다.
3. 지적 내용과 「도움이 안 됨」 표시를 보고 항목을 누른다. 더 있으면 「검토 다음 쪽」을 누른다.
4. 「답변 검토」에서 「질문」·「답변」·「당시 근거」·「지적」을 비교한다.

답변에 쓰인 자료의 조회 권한이 없는 항목은 목록에 나오지 않는다. 이미 조치한 항목은 「처리 완료」나 「반려」 상태에서 찾는다.

## AI 답변의 검색 문제와 해석 문제를 구별하는 이유
```rag-meta
원천: nori-ai-integration/front/src/readable.tsx @ a790f1af281a ; 원인 이름 L13
원천: nori-ai-integration/front/src/review.tsx @ a790f1af281a ; 당시 근거·원인 선택 L213~226
원천: nori-ai-integration/front/src/review.tsx @ a790f1af281a ; 원인별 입력 항목 L66~117
원천: nori-ai-broker/src/nori_ai_broker/review.py @ cec39520634c ; 용어·정답 재사용 L295~335
원천: nori-ai-broker/src/nori_ai_broker/review.py @ cec39520634c ; 원인이 문서인 문항의 답변 불가 표시 L365~371
원천: nori-ai-broker/src/nori_ai_broker/knowledge/search.py @ cec39520634c ; 검색에 용어·위치 반영 L167~176
```

원인에 따라 고칠 내용이 다르기 때문이다. 필요한 문서를 찾지 못한 검색 문제는 「자료 검색」, 근거는 맞는데 답변이 잘못 해석한 문제는 「답변」을 원인으로 고른다.

「당시 근거」를 펼쳐 「답변」과 비교한다. 필요한 내용이 문서에는 있는데 근거에 없으면 검색 문제다. 근거에 있는데 답변이 다르게 말하면 해석 문제다. 문서에도 없으면 원인은 「문서」다.

「자료 검색」을 고르면 「용어」도 넣는다. 다음 질문에 등록한 약어가 있으면 그 풀이를 문서 검색에 함께 쓴다. 「답변」을 고르면 「용어」 칸은 나오지 않는다.

## AI 답변 검토에서 원인을 골라 교정 내용 입력하기
```rag-meta
원천: nori-ai-integration/front/src/review.tsx @ a790f1af281a ; 근거 종류 판정 L40~42
원천: nori-ai-integration/front/src/review.tsx @ a790f1af281a ; 원인별 필수 입력 L66~117
원천: nori-ai-integration/front/src/review.tsx @ a790f1af281a ; 입력 칸 L166~203
원천: nori-ai-integration/front/src/review.tsx @ a790f1af281a ; 원인 선택·조치 제출 L218~228
원천: nori-ai-broker/src/nori_ai_broker/review.py @ cec39520634c ; 조치 뒤 상태 L375~377
```

1. 「검토 대기」 항목을 열고 「검토 조치」의 「원인」을 고른다.
2. 원인에 맞는 칸을 채운다.

| 원인 | 입력할 칸 |
|---|---|
| 문서 | 「조치 메모」. 고칠 문서를 알면 「문서 위치」 |
| 자료 검색 | 「문서 위치」·「정답 문장」·「핵심 사실」·「용어」 |
| 답변 | 「문서 위치」·「정답 문장」·「핵심 사실」 |
| 반려 | 「조치 메모」 |

3. 「조치 제출」을 누른다. 상태가 「처리 완료」로 바뀐다. 「반려」를 고르면 「반려」가 된다.

근거에 문서가 없는 답변은 「실시간 근거 전용: 조치 메모만 보냅니다.」가 나오고 「조치 메모」만 적는다.

## AI 답변 교정이 정답 세트 문항으로 등록되는 조건
```rag-meta
원천: nori-ai-integration/front/src/review.tsx @ a790f1af281a ; 기존 조치·재발 문항 L217~228
원천: nori-ai-broker/src/nori_ai_broker/review.py @ cec39520634c ; 문서 위치 검사 L230~272
원천: nori-ai-broker/src/nori_ai_broker/review.py @ cec39520634c ; 원문 일치 검사 L280~292
원천: nori-ai-broker/src/nori_ai_broker/review.py @ cec39520634c ; 재발 문항 생성 L351~377
원천: nori-ai-broker/src/nori_ai_broker/review.py @ cec39520634c ; 의견 변경 때 문항 해제 L132~137
원천: nori-ai-broker/migrations/versions/0006_answers.py @ cec39520634c ; 문서 변경 때 문항 해제 L64~81
원천: nori-ai-gateway/modules/apps/ai-gateway-acceptance-cli/src/main/java/com/nori/ai/gateway/eval/answer/GatewayClient.java @ 2d31b7baf9c9 ; 재발 문항 읽기 L28~51
원천: nori-ai-gateway/modules/apps/ai-gateway-acceptance-cli/src/main/java/com/nori/ai/gateway/eval/answer/QuestionSet.java @ 2d31b7baf9c9 ; 문제 세트에 합치기 L58~61
```

별도 등록 단추는 없다. 「검토 대기」 항목에 「문서 위치」를 넣은 조치가 저장되면 정답 세트에 넣을 재발 문항이 자동으로 만들어진다.

「문서 위치」는 지금 쓰는 문서의 경로·판본·절·줄과 맞아야 한다. 「자료 검색」·「답변」이면 「정답 문장」과 「핵심 사실」도 그 위치의 원문과 같아야 한다.

「반려」, 「조치 메모」만 보낸 조치, 「문서 위치」가 없는 조치는 문항을 만들지 않는다.

조치 뒤 「기존 조치 · 재발 문항」을 펼쳐 만들어졌는지 확인한다. 사용자가 의견을 바꿔 다시 보내거나 그 문서가 바뀌면 그 문항은 쓰지 않는다.
