"""python-hwpx 공개 API 위에서 hwp-agent가 쓰는 작은 접근자 (#141).

python-hwpx 7.0은 공개 이름을 8.0까지 고정했지만, 밑줄 붙은 내부 이름
(``HwpxOxmlHeader._char_properties_element``, ``HwpxPackage._manifest_element``,
``HwpxDocument._root`` 등)은 예고 없이 바뀔 수 있다. 여기 접근자는 공개
속성(``doc.oxml``·``doc.package``·``header.element``·``package.manifest_tree()``)만
써서 같은 요소를 돌려준다. 동작은 내부 메서드의 ``create=False`` 호출과 같다.
"""

from __future__ import annotations

from typing import Any

_HH = "{http://www.hancom.co.kr/hwpml/2011/head}"
_OPF = "{http://www.idpf.org/2007/opf/}"


def first_header(doc: Any) -> Any | None:
    """문서의 첫 header 파트(``HwpxOxmlHeader``), 없으면 None."""
    headers = doc.oxml.headers
    return headers[0] if headers else None


def _ref_list_child(header: Any, tag: str) -> Any | None:
    if header is None:
        return None
    ref_list = header.element.find(f"{_HH}refList")
    return ref_list.find(f"{_HH}{tag}") if ref_list is not None else None


def char_properties(header: Any) -> Any | None:
    """header 의 ``<hh:refList>/<hh:charProperties>``, 없으면 None (만들지 않는다)."""
    return _ref_list_child(header, "charProperties")


def para_properties(header: Any) -> Any | None:
    """header 의 ``<hh:refList>/<hh:paraProperties>``, 없으면 None (만들지 않는다)."""
    return _ref_list_child(header, "paraProperties")


def manifest_element(package: Any) -> Any | None:
    """content.hpf 의 ``<opf:manifest>`` 요소, 없으면 None.

    ``manifest_tree()`` 가 돌려주는 트리는 패키지가 저장 때 쓰는 바로 그 트리라, 여기서 고친
    내용은 :meth:`HwpxPackage.add_manifest_item` 등과 같은 경로로 저장된다.
    """
    return package.manifest_tree().find(f"{_OPF}manifest")
