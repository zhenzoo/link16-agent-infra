"""Reference-based checks for proposal definition rows and native purchase cards."""
import re

from bs4 import BeautifulSoup


def definition_cells(html, cell_id):
    dom = BeautifulSoup(html, "html.parser")
    hits = dom.find_all(id=cell_id)
    if len(hits) != 1:
        raise ValueError("无法唯一定位定义表行：" + cell_id)
    row = hits[0] if hits[0].name == "tr" else hits[0].find_parent("tr")
    if row is None:
        raise ValueError("锚点不在表格行")
    return row.find_all(["th", "td"], recursive=False)


def definition_lines(cell):
    for br in cell.find_all("br"):
        br.replace_with("\n")
    return [v.strip() for v in cell.get_text().splitlines() if v.strip()]


def compare_lines(source, output):
    if not source or not output or len(output) > len(source) or max(map(len, output)) > max(map(len, source)):
        raise ValueError("定义的行数或单行长度超过所选参照；请在原单复核拆行与内容")


def check_definition_row(reference, reference_id, candidate, candidate_id):
    expected = definition_cells(reference, reference_id)
    actual = definition_cells(candidate, candidate_id)
    def layout(cells):
        return [(c.name, sorted(c.get("class", [])), c.get("rowspan", "1"),
                 c.get("colspan", "1")) for c in cells]
    if len(expected) != 3 or layout(expected) != layout(actual):
        raise ValueError("功能点、状态、定义的列及样式须与参照行一致")
    number = actual[0].select_one(".number")
    if (not number or not re.fullmatch(r"\d+(?:\.\d+)+", number.get_text(strip=True))
            or actual[0].get_text(strip=True) == number.get_text(strip=True) or not actual[1].get_text(strip=True)
            or actual[2].find(["table", "p", "ul", "ol", "div"])):
        raise ValueError("须保留功能编号、独立状态及逐行定义")
    compare_lines(definition_lines(expected[2]), definition_lines(actual[2]))


def check_definition_card(reference, reference_id, card, number):
    expected = definition_cells(reference, reference_id)
    if (len(expected) != 3 or card.get("schema") != "2.0"
            or not re.fullmatch(r"\d+(?:\.\d+)+", number)):
        raise ValueError("原生定义卡须指定三格参照行和功能编号")
    matches = []
    for table in card.get("body", {}).get("elements", []):
        if table.get("tag") != "table":
            continue
        columns = table.get("columns", [])
        if [c.get("display_name") for c in columns] != ["功能点", "状态", "定义"]:
            continue
        keys = [c.get("name") for c in columns]
        if len(set(keys)) != 3 or not all(keys):
            raise ValueError("定义卡的三列须分别绑定数据字段")
        for row in table.get("rows", []):
            title, status, value = [row.get(k) for k in keys]
            if isinstance(title, str) and re.match(re.escape(number) + r"\s+\S", title.strip()):
                if not isinstance(status, str) or not status.strip() or not isinstance(value, str):
                    raise ValueError("定义卡缺少状态或逐行定义")
                matches.append([v.strip() for v in value.splitlines() if v.strip()])
    if len(matches) != 1:
        raise ValueError("原生定义表须按功能点、状态、定义三列唯一定位目标功能")
    compare_lines(definition_lines(expected[2]), matches[0])


def check_purchase_card(card):
    if card.get("schema") != "2.0":
        raise ValueError("采购卡须使用原生 2.0 卡片")
    tables = []
    titles = []
    elements = card.get("body", {}).get("elements", [])
    for index, elem in enumerate(elements):
        if elem.get("tag") != "table":
            continue
        previous = elements[index - 1] if index else {}
        heading = previous.get("content", "") if previous.get("tag") == "markdown" else ""
        titles.append(heading.strip().strip("#* ：:").strip())
        tables.append(elem)
    if len(tables) < 2:
        raise ValueError("采购卡须分别包含前置简要需求规格表与量价表")
    headers = []
    for table in tables:
        cols = table.get("columns", [])
        keys = [c.get("name") for c in cols]
        rows = table.get("rows", [])
        if (not keys or not all(isinstance(k, str) and k for k in keys) or len(set(keys)) != len(keys)
                or not rows or any(not isinstance(r, dict) or any(k not in r for k in keys) for r in rows)):
            raise ValueError("原生表格须有唯一列名和完整数据行")
        headers.append([str(c.get("display_name", "")).strip() for c in cols])
    financial = (r"年产量", r"^(?!.*成本).*零售价", r"^(?!.*售价).*成本", r"售价.*(?:[∶:：／/比与].*成本|成本比)")
    def finance_indices(names):
        return [next((i for i, name in enumerate(names) if re.search(p, name)), -1) for p in financial]
    for idx, names in enumerate(headers):
        mapped = finance_indices(names)
        if -1 not in mapped and len(set(mapped)) == 4:
            specs = []
            for table, prior, title in zip(tables[:idx], headers[:idx], titles[:idx]):
                if (-1 not in finance_indices(prior) or len(prior) < 2
                        or not all(prior) or len(set(prior)) != len(prior)):
                    continue
                matrix = prior[0] == "项目" and title in {"简要规格", "简要需求规格", "需求规格", "核心规格"}
                if matrix or any(re.search("规格|需求|参数|指标", n) for n in prior):
                    specs.append(table)
            if not specs:
                raise ValueError("简要需求规格表应位于量价表之前")
            accessories = set()
            for table, labels in zip(tables, headers):
                for col, label in zip(table["columns"], labels):
                    if re.fullmatch(r"(?:配件|附件)(?:名称|清单)?", label):
                        accessories.update(str(row[col["name"]]).strip() for row in table["rows"])
            for table in specs:
                for row in table["rows"]:
                    cells = [str(row[c["name"]]).strip() if row[c["name"]] is not None else ""
                             for c in table["columns"]]
                    if (not all(cells) or any(cell in accessories for cell in cells)
                            or any(re.match(r"^(?:随附|标配)?(?:附件|配件)(?:$|[：:（(]|名称|项目|清单)", cell)
                                   for cell in cells)):
                        raise ValueError("简要规格表须有完整需求，配件须另外列出")
            keys = [tables[idx]["columns"][i]["name"] for i in mapped]
            for row in tables[idx]["rows"]:
                quantity, price, cost, ratio = [str(row[k]).strip() if row[k] is not None else "" for k in keys]
                if not all((quantity, price, cost, ratio)):
                    raise ValueError("量价表缺少数据")
                unit = re.sub(r"[\d\s,.十百千万亿]", "", quantity).strip()
                header_unit = re.search(r"[（(/／]\s*[^）)/／\s]+", names[mapped[0]])
                if not re.search(r"\d", quantity) or not (unit or header_unit):
                    raise ValueError("预计年产量须给数值及数量单位")
                for i, amount in ((1, price), (2, cost)):
                    if (not re.search(r"\d", amount) or not re.search(
                            r"[$¥￥€£元圆円]|USD|CNY|RMB|EUR|GBP|JPY|HKD", names[mapped[i]] + amount, re.I)):
                        raise ValueError("零售价和预估成本须标数值及币种")
                if len(re.findall(r"\d[\d,]*(?:\.\d+)?", cost)) != 1:
                    raise ValueError("每个规格的预估成本须为有依据的单点估计")
                if not re.fullmatch(r"\d+(?:\.\d)?(?:\s*[∶:：/]\s*1|倍)?", ratio):
                    raise ValueError("售价成本比须为至多一位小数的倍数")
            return
    raise ValueError("量价表须在同一表中分别列出年产量、零售价、预估成本和售价成本比")
