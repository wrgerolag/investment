from app.config import load_settings
from app.data.asset import is_ambiguous, resolve_asset, resolve_asset_or_none

settings = load_settings()
for code in ("000001", "000905", "000016", "510300", "600519", "518880", "999999"):
    cands = [k for k in [resolve_asset_or_none(code, settings=settings)]]
    from app.data.asset import candidates_for
    print(code, "candidates=", [str(k) for k in candidates_for(code, settings=settings)],
          "->", resolve_asset(code, settings=settings, allow_unknown=True),
          "ambiguous=", is_ambiguous(code, settings=settings))
