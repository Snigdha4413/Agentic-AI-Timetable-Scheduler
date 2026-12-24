import tomllib

import connect_database as cd

REF = "postgres.abcdefgh"
HOST = "aws-0-us-east-1.pooler.supabase.com"


def test_reads_the_address_whatever_stands_for_the_password():
    for pw in ("[YOUR-PASSWORD]", "abc", "p@ss:w/rd#1", "[secret]"):
        a, problem = cd.read_address(f' "postgresql://{REF}:{pw}@{HOST}:5432/postgres" ')
        assert problem is None and (a["user"], a["host"], a["port"]) == (REF, HOST, 5432)
    assert cd.read_address(f"postgresql://{REF}:x@{HOST}:6543/postgres")[0]["port"] == 5432


def test_says_which_wrong_address_it_is():
    assert "Session pooler" in cd.read_address("postgresql://postgres:x@db.abcdefgh.supabase.co:5432/postgres")[1]
    assert "after the dot" in cd.read_address(f"postgresql://postgres:x@{HOST}:5432/postgres")[1]
    assert "full address" in cd.read_address("hello")[1]


def test_saving_keeps_the_other_secrets(tmp_path, monkeypatch):
    f = tmp_path / ".streamlit" / "secrets.toml"
    f.parent.mkdir()
    f.write_text('GEMINI_API_KEY = "k"\nDATABASE_URL = "old"\n', encoding="utf-8")
    monkeypatch.setattr(cd, "SECRETS", f)
    a, _ = cd.read_address(f"postgresql://{REF}:x@{HOST}:5432/postgres")
    cd.save_secret(cd.make_url(a, 'p@"s\\s'))
    got = tomllib.loads(f.read_text(encoding="utf-8"))
    assert got["GEMINI_API_KEY"] == "k" and "p%40%22s%5Cs@" in got["DATABASE_URL"]
