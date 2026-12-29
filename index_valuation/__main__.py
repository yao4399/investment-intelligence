from .cli import main
from .collection_reliability import CollectionUnavailable
import json


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except CollectionUnavailable as exc:
        print(json.dumps({'collection_diagnostics': [exc.diagnostics]}, ensure_ascii=False))
        raise SystemExit(3)
