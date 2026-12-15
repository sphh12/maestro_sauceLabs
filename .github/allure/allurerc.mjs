// CI 리포트용 Allure 3 설정 — 워크플로가 `npx allure@3.x generate -c .github/allure/allurerc.mjs` 로 쓴다.
// npx 로 받은 allure 는 이 파일 위치에서 import 할 수 없으므로 defineConfig 없이 객체를 그대로 내보낸다.
// 리포트 이름은 워크플로마다 --report-name 으로 넘긴다(Android / iOS).
export default {
  plugins: {
    awesome: {
      options: {
        // 한 파일(index.html)로 만든다 — 기본(여러 파일) 리포트는 file:// 로 열면 데이터를 못 읽어 화면이 빈다(2026-12-15 실측)
        singleFile: true,
        // 화면 언어 기본값. 리포트 아래쪽 언어 메뉴에서 바꿀 수 있다
        reportLanguage: "kr",
      },
    },
  },
};
