import os
import requests
import pandas as pd
import psycopg2

from pathlib import Path
from dotenv import load_dotenv
from psycopg2.extras import execute_values
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry


# ============================================================
# 1. CONFIGURAÇÕES DO PROJETO HÉLIO
# ============================================================

def localizar_projeto():

    configurado = os.getenv("HELIO_PROJECT_ROOT")

    if configurado:
        raiz = Path(configurado).expanduser().resolve()

        if (raiz / "manage.py").is_file():
            return raiz

    atual = Path.cwd().resolve()

    for raiz in (atual, *atual.parents):

        if (raiz / "manage.py").is_file():
            return raiz

    raise RuntimeError(
        "Execute o notebook dentro do projeto Hélio "
        "ou configure HELIO_PROJECT_ROOT."
    )


PROJECT_ROOT = localizar_projeto()

load_dotenv(PROJECT_ROOT / ".env")

DB_CONFIG = {
    "host": "127.0.0.1",
    "port": 5433,
    "dbname": os.getenv("PGDATABASE"),
    "user": os.getenv("PGUSER"),
    "password": os.getenv("PGPASSWORD"),
    "connect_timeout": 15
}

ANO_INICIAL = 2000
ANO_FINAL = 2025

# False: somente coleta e visualiza os dados.
# True: coleta e grava os dados no PostgreSQL.
GRAVAR_BANCO = False

BASE_URL = (
    "https://servicodados.ibge.gov.br/api/v3/agregados"
)

LOCALIDADES_BA = "N6[N3[29]]"


# ============================================================
# 2. CONFIGURAÇÃO DAS REQUISIÇÕES
# ============================================================

session = requests.Session()

retry = Retry(
    total=5,
    backoff_factor=2,
    status_forcelist=[429, 500, 502, 503, 504],
    allowed_methods=["GET"]
)

session.mount("https://", HTTPAdapter(max_retries=retry))


def consultar_api(url, params=None):

    resposta = session.get(
        url,
        params=params,
        timeout=(30, 180)
    )

    resposta.raise_for_status()

    return resposta.json()


# ============================================================
# 3. FUNÇÕES AUXILIARES
# ============================================================

def converter_inteiro(valor):

    texto = str(valor).strip()

    if texto.isdigit():
        return int(texto)

    return None


def converter_float(valor):

    try:
        return float(valor)

    except (ValueError, TypeError):
        return None


def extrair_series(dados):

    for variavel in dados:

        for resultado in variavel.get("resultados", []):

            for serie in resultado.get("series", []):

                yield serie, resultado.get(
                    "classificacoes", []
                )


def consultar_agregado(
    tabela,
    periodos,
    variavel,
    localidades=LOCALIDADES_BA,
    classificacao=None
):

    url = (
        f"{BASE_URL}/{tabela}/periodos/"
        f"{periodos}/variaveis/{variavel}"
    )

    params = {
        "localidades": localidades
    }

    if classificacao:
        params["classificacao"] = classificacao

    dados = consultar_api(url, params)

    if not isinstance(dados, list) or not dados:
        raise RuntimeError(
            f"Resposta vazia ou inválida: tabela {tabela}"
        )

    return dados


# ============================================================
# 4. COLETA E CONSOLIDAÇÃO DOS DADOS DO IBGE
# ============================================================

def obter_demografia_bahia():

    registros = {}
    areas_municipios = {}
    densidades_2022 = {}
    dados_sexo = {}

    # --------------------------------------------------------
    # 4.1. DICIONÁRIO DE MUNICÍPIOS
    # --------------------------------------------------------

    print("1. Obtendo municípios da Bahia...")

    url_municipios = (
        "https://servicodados.ibge.gov.br/api/v1/"
        "localidades/estados/29/municipios"
    )

    municipios = consultar_api(url_municipios)

    mapa_municipios = {
        str(m["id"]): m["nome"].strip().upper()
        for m in municipios
    }

    ids_municipios = list(mapa_municipios.keys())

    lotes_municipios = [
        ids_municipios[i:i + 100]
        for i in range(0, len(ids_municipios), 100)
    ]

    print(f"   Municípios: {len(ids_municipios)}")

    # --------------------------------------------------------
    # FUNÇÃO PARA ADICIONAR POPULAÇÃO
    # --------------------------------------------------------

    def adicionar_populacao(codigo, ano, valor, fonte):

        codigo = str(codigo)
        ano = int(ano)

        populacao = converter_inteiro(valor)

        if codigo not in mapa_municipios:
            return

        if populacao is None:
            return

        chave = (codigo, ano)

        # Os censos são inseridos antes das estimativas.
        # Um registro existente não será sobrescrito.

        if chave not in registros:

            registros[chave] = {
                "id_municipio": codigo,
                "municipio": mapa_municipios[codigo],
                "ano": ano,
                "populacao": populacao,
                "fonte": fonte
            }

    # --------------------------------------------------------
    # 4.2. ÁREA TERRITORIAL
    # Tabela 4714 | Variável 6318
    # --------------------------------------------------------

    print("2. Coletando área territorial...")

    dados_area = consultar_agregado(
        tabela=4714,
        periodos="2022",
        variavel=6318
    )

    for serie, _ in extrair_series(dados_area):

        codigo = str(serie["localidade"]["id"])

        area = converter_float(
            serie["serie"].get("2022")
        )

        if area is not None and area > 0:
            areas_municipios[codigo] = area

    # --------------------------------------------------------
    # 4.3. DENSIDADE DEMOGRÁFICA OFICIAL DE 2022
    # Tabela 4714 | Variável 614
    # --------------------------------------------------------

    print("3. Coletando densidade demográfica de 2022...")

    dados_densidade = consultar_agregado(
        tabela=4714,
        periodos="2022",
        variavel=614
    )

    for serie, _ in extrair_series(dados_densidade):

        codigo = str(serie["localidade"]["id"])

        densidades_2022[codigo] = converter_float(
            serie["serie"].get("2022")
        )

    # --------------------------------------------------------
    # 4.4. POPULAÇÃO TOTAL - CENSO 2022
    # Tabela 4714 | Variável 93
    # --------------------------------------------------------

    print("4. Coletando população do Censo 2022...")

    dados_2022 = consultar_agregado(
        tabela=4714,
        periodos="2022",
        variavel=93
    )

    for serie, _ in extrair_series(dados_2022):

        adicionar_populacao(
            serie["localidade"]["id"],
            2022,
            serie["serie"].get("2022"),
            "Censo 2022"
        )

    # --------------------------------------------------------
    # 4.5. POPULAÇÃO TOTAL - CENSOS 2000 E 2010
    # Tabela 202 | Variável 93
    # --------------------------------------------------------

    print("5. Coletando Censos 2000 e 2010...")

    dados_censos = consultar_agregado(
        tabela=202,
        periodos="2000|2010",
        variavel=93,
        classificacao="2[0]|1[0]"
    )

    for serie, _ in extrair_series(dados_censos):

        codigo = serie["localidade"]["id"]

        for ano in ["2000", "2010"]:

            adicionar_populacao(
                codigo,
                ano,
                serie["serie"].get(ano),
                f"Censo {ano}"
            )

    # --------------------------------------------------------
    # 4.6. CONTAGEM DA POPULAÇÃO 2007
    # Tabela 793 | Variável 93
    # --------------------------------------------------------

    print("6. Coletando população de 2007...")

    dados_2007 = consultar_agregado(
        tabela=793,
        periodos="2007",
        variavel=93
    )

    for serie, _ in extrair_series(dados_2007):

        adicionar_populacao(
            serie["localidade"]["id"],
            2007,
            serie["serie"].get("2007"),
            "IBGE 2007 - Contagem/Estimativa"
        )

    # --------------------------------------------------------
    # 4.7. ESTIMATIVAS ANUAIS
    # Tabela 6579 | Variável 9324
    # --------------------------------------------------------

    print("7. Coletando estimativas anuais...")

    periodos = consultar_api(
        f"{BASE_URL}/6579/periodos"
    )

    periodos_disponiveis = {
        str(p["id"]) for p in periodos
    }

    anos_estimativas = [
        str(ano)
        for ano in range(ANO_INICIAL, ANO_FINAL + 1)
        if str(ano) in periodos_disponiveis
    ]

    for ano in anos_estimativas:

        print(f"   Processando estimativa {ano}...")

        for lote in lotes_municipios:

            localidades = "N6[" + ",".join(lote) + "]"

            dados_estimativas = consultar_agregado(
                tabela=6579,
                periodos=ano,
                variavel=9324,
                localidades=localidades
            )

            for serie, _ in extrair_series(
                dados_estimativas
            ):

                adicionar_populacao(
                    serie["localidade"]["id"],
                    ano,
                    serie["serie"].get(ano),
                    "Estimativa IBGE"
                )

    # --------------------------------------------------------
    # 4.8. POPULAÇÃO POR SEXO
    # Classificação 2:
    # 4 = Homens
    # 5 = Mulheres
    # --------------------------------------------------------

    def processar_sexo(dados, fonte):

        for serie, classificacoes in extrair_series(dados):

            sexo_id = None

            for classificacao in classificacoes:

                if str(classificacao.get("id")) == "2":

                    categorias = classificacao.get(
                        "categoria", {}
                    )

                    if categorias:

                        sexo_id = str(
                            next(iter(categorias))
                        )

            if sexo_id not in ["4", "5"]:
                continue

            coluna = (
                "populacao_masculina"
                if sexo_id == "4"
                else "populacao_feminina"
            )

            codigo = str(serie["localidade"]["id"])

            for ano, valor in serie.get("serie", {}).items():

                valor = converter_inteiro(valor)

                if valor is None:
                    continue

                chave = (codigo, int(ano))

                if chave not in dados_sexo:

                    dados_sexo[chave] = {
                        "populacao_masculina": None,
                        "populacao_feminina": None,
                        "fonte_sexo": fonte
                    }

                anterior = dados_sexo[chave].get(coluna)

                if anterior is not None and anterior != valor:
                    raise ValueError(
                        f"Valores conflitantes: {chave}, {coluna}"
                    )

                dados_sexo[chave][coluna] = valor

    # Censos 2000 e 2010

    print("8. Coletando população por sexo - 2000 e 2010...")

    dados_sexo_00_10 = consultar_agregado(
        tabela=202,
        periodos="2000|2010",
        variavel=93,
        classificacao="2[4,5]|1[0]"
    )

    processar_sexo(
        dados_sexo_00_10,
        "Censo IBGE - Tabela 202"
    )

    # Censo 2022

    print("9. Coletando população por sexo - 2022...")

    dados_sexo_2022 = consultar_agregado(
        tabela=9514,
        periodos="2022",
        variavel=93,
        classificacao="2[4,5]|287[0]|286[0]"
    )

    processar_sexo(
        dados_sexo_2022,
        "Censo IBGE - Tabela 9514"
    )

    if not dados_sexo:
        raise RuntimeError(
            "Nenhum dado por sexo foi identificado."
        )

    # --------------------------------------------------------
    # 4.9. CONSOLIDAÇÃO FINAL
    # --------------------------------------------------------

    print("10. Consolidando os dados...")

    resultado = []

    for chave, registro in registros.items():

        codigo, ano = chave

        populacao = registro["populacao"]

        area = areas_municipios.get(codigo)

        densidade = (
            round(populacao / area, 2)
            if area is not None and area > 0
            else None
        )

        # Prioriza a densidade oficial para 2022

        if ano == 2022:

            densidade_oficial = densidades_2022.get(codigo)

            if densidade_oficial is not None:
                densidade = densidade_oficial

        sexo = dados_sexo.get(chave, {})

        resultado.append({

            "id_municipio": codigo,

            "municipio": registro["municipio"],

            "ano": ano,

            "populacao": populacao,

            "populacao_masculina": sexo.get(
                "populacao_masculina"
            ),

            "populacao_feminina": sexo.get(
                "populacao_feminina"
            ),

            "area_territorial_km2": area,

            "densidade_demografica": densidade,

            "fonte": registro["fonte"],

            "fonte_sexo": sexo.get("fonte_sexo")

        })

    df = pd.DataFrame(resultado)

    if df.empty:
        raise RuntimeError("Nenhum registro coletado.")

    df = df.sort_values(
        by=["municipio", "ano"]
    ).reset_index(drop=True)

    # Preserva inteiros mesmo quando houver valores nulos

    colunas_inteiras = [
        "ano",
        "populacao",
        "populacao_masculina",
        "populacao_feminina"
    ]

    for coluna in colunas_inteiras:
        df[coluna] = df[coluna].astype("Int64")

    if df.duplicated(
        subset=["id_municipio", "ano"]
    ).any():

        raise ValueError(
            "Foram encontrados registros duplicados."
        )

    print(f"\nTotal de registros: {len(df):,}")

    return df


# ============================================================
# 5. CONEXÃO COM O POSTGRESQL
# ============================================================

def conectar_postgresql():

    for campo in ["dbname", "user", "password"]:

        if not DB_CONFIG[campo]:

            raise RuntimeError(
                f"Configuração ausente: {campo}. "
                "Verifique o arquivo .env."
            )

    print("\nConectando ao PostgreSQL do Hélio...")

    conexao = psycopg2.connect(**DB_CONFIG)

    print("Conexão estabelecida com sucesso!")

    return conexao


# ============================================================
# 6. CRIAÇÃO DA TABELA
# ============================================================

def criar_tabela(cursor):

    sql = """
        CREATE TABLE IF NOT EXISTS
        public.ibge_demografia_bahia (

            id_municipio VARCHAR(7) NOT NULL,
            municipio VARCHAR(150) NOT NULL,
            ano INTEGER NOT NULL,
            populacao BIGINT NOT NULL,
            populacao_masculina BIGINT,
            populacao_feminina BIGINT,
            area_territorial_km2 DOUBLE PRECISION,
            densidade_demografica DOUBLE PRECISION,
            fonte VARCHAR(100),
            fonte_sexo VARCHAR(100),

            PRIMARY KEY (id_municipio, ano)

        );
    """

    cursor.execute(sql)

    print("Tabela verificada/criada com sucesso!")


# ============================================================
# 7. INSERÇÃO E ATUALIZAÇÃO DOS DADOS
# ============================================================

def salvar_postgresql(df):

    colunas = [

        "id_municipio",
        "municipio",
        "ano",
        "populacao",
        "populacao_masculina",
        "populacao_feminina",
        "area_territorial_km2",
        "densidade_demografica",
        "fonte",
        "fonte_sexo"

    ]

    # Converte valores ausentes do Pandas em NULL do SQL

    df_banco = df[colunas].astype(object)

    df_banco = df_banco.where(
        pd.notna(df_banco),
        None
    )

    registros = list(
        df_banco.itertuples(
            index=False,
            name=None
        )
    )

    sql = """
        INSERT INTO public.ibge_demografia_bahia (

            id_municipio,
            municipio,
            ano,
            populacao,
            populacao_masculina,
            populacao_feminina,
            area_territorial_km2,
            densidade_demografica,
            fonte,
            fonte_sexo

        )

        VALUES %s

        ON CONFLICT (id_municipio, ano)

        DO UPDATE SET

            municipio = EXCLUDED.municipio,
            populacao = EXCLUDED.populacao,

            populacao_masculina =
                EXCLUDED.populacao_masculina,

            populacao_feminina =
                EXCLUDED.populacao_feminina,

            area_territorial_km2 =
                EXCLUDED.area_territorial_km2,

            densidade_demografica =
                EXCLUDED.densidade_demografica,

            fonte = EXCLUDED.fonte,

            fonte_sexo = EXCLUDED.fonte_sexo;
    """

    conexao = conectar_postgresql()

    try:

        with conexao.cursor() as cursor:

            criar_tabela(cursor)

            print("Inserindo/atualizando registros...")

            execute_values(
                cursor,
                sql,
                registros,
                page_size=1000
            )

            cursor.execute("""
                SELECT COUNT(*)
                FROM public.ibge_demografia_bahia;
            """)

            total_banco = cursor.fetchone()[0]

        conexao.commit()

        print("\nCarga concluída com sucesso!")

        print(
            f"Registros processados: {len(registros):,}"
        )

        print(
            f"Total de registros no banco: {total_banco:,}"
        )

    except Exception:

        conexao.rollback()

        print("Erro na carga. Transação revertida.")

        raise

    finally:

        conexao.close()

        print("Conexão encerrada.")


# ============================================================
# 8. EXECUÇÃO DO PIPELINE
# ============================================================

print("=" * 60)
print("PIPELINE IBGE - PROJETO HÉLIO")
print("=" * 60)

df_demografia = obter_demografia_bahia()

print("\nAmostra dos dados consolidados:")

display(df_demografia.head(20))

if GRAVAR_BANCO:

    salvar_postgresql(df_demografia)

else:

    print(
        "\nModo de visualização: "
        "nenhum dado foi gravado no PostgreSQL."
    )

    print(
        "Altere GRAVAR_BANCO para True "
        "para habilitar a carga."
    )