"""Bilingual aliases for known Olist enumerations; values remain warehouse keys."""

from app.agent.olist_catalog import PAYMENT_TYPES

STATES = {
    "AC": ("Acre", "阿克里州"),
    "AL": ("Alagoas", "阿拉戈斯州"),
    "AP": ("Amapá", "阿马帕州"),
    "AM": ("Amazonas", "亚马孙州", "亚马逊州"),
    "BA": ("Bahia", "巴伊亚州"),
    "CE": ("Ceará", "塞阿拉州"),
    "DF": ("Distrito Federal", "联邦区", "巴西利亚"),
    "ES": ("Espírito Santo", "圣埃斯皮里图州"),
    "GO": ("Goiás", "戈亚斯州"),
    "MA": ("Maranhão", "马拉尼昂州"),
    "MT": ("Mato Grosso", "马托格罗索州"),
    "MS": ("Mato Grosso do Sul", "南马托格罗索州"),
    "MG": ("Minas Gerais", "米纳斯吉拉斯州"),
    "PA": ("Pará", "帕拉州"),
    "PB": ("Paraíba", "帕拉伊巴州"),
    "PR": ("Paraná", "巴拉那州"),
    "PE": ("Pernambuco", "伯南布哥州"),
    "PI": ("Piauí", "皮奥伊州"),
    "RJ": ("Rio de Janeiro", "里约热内卢州", "里约州"),
    "RN": ("Rio Grande do Norte", "北里奥格兰德州"),
    "RS": ("Rio Grande do Sul", "南里奥格兰德州"),
    "RO": ("Rondônia", "朗多尼亚州"),
    "RR": ("Roraima", "罗赖马州"),
    "SC": ("Santa Catarina", "圣卡塔琳娜州"),
    "SP": ("São Paulo", "圣保罗州"),
    "SE": ("Sergipe", "塞尔希培州"),
    "TO": ("Tocantins", "托坎廷斯州"),
}
STATUSES = {
    "created": ("已创建",),
    "approved": ("已批准",),
    "invoiced": ("已开票",),
    "processing": ("处理中",),
    "shipped": ("已发货",),
    "delivered": ("已送达", "已签收"),
    "unavailable": ("不可用",),
    "canceled": ("已取消",),
}
# Only explicitly known translations; other category labels use their real keys.
CATEGORIES = {
    "furniture_decor": ("moveis_decoracao", "家具装饰"),
    "health_beauty": ("beleza_saude", "健康美容", "美妆健康"),
    "bed_bath_table": ("cama_mesa_banho", "床浴餐桌用品"),
    "sports_leisure": ("esporte_lazer", "运动休闲"),
    "computers_accessories": ("informatica_acessorios", "电脑配件"),
    "watches_gifts": ("relogios_presentes", "手表礼品"),
    "housewares": ("utilidades_domesticas", "家居用品"),
    "telephony": ("telefonia", "电话通信"),
    "automotive": ("automotivo", "汽车用品"),
    "toys": ("brinquedos", "玩具"),
}


def aliases_for(column: str, value: str) -> list[str]:
    aliases = [value.replace("_", " ")] if "_" in value else []
    if column in {"customers.customer_state", "sellers.seller_state"}:
        aliases.extend(STATES.get(value, ()))
    elif column == "orders.order_status":
        aliases.extend(STATUSES.get(value, ()))
    elif column == "order_payments.payment_type" and value in PAYMENT_TYPES:
        aliases.append(PAYMENT_TYPES[value])
    elif column == "products.category_en":
        aliases.extend(CATEGORIES.get(value, ()))
    elif column == "products.product_category_name":
        for english, translations in CATEGORIES.items():
            if value == translations[0]:
                aliases.extend([english, english.replace("_", " "), *translations[1:]])
    return list(dict.fromkeys(aliases))
