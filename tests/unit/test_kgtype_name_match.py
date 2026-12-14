from vitalgraph.kg_impl.kgtype_name_match import name_match, stems


def test_name_match_is_the_share_of_the_name_the_query_mentions():
    assert name_match("killing someone", "Killing") == 1.0
    assert name_match("killing someone", "Suicide_attack") == 0.0
    assert name_match("paying a bill", "Commerce_pay") == 0.5
    assert name_match("lending money", "Lending") == 1.0
    assert name_match("anything", "") == 0.0


def test_names_split_on_case_and_underscores_and_drop_stopwords():
    assert stems("CommercePay") == stems("Commerce_pay") == stems("commerce pay")
    assert stems("Being_born") == stems("being born") == stems("BeingBorn")
    assert "the" not in stems("The_end") and "end" in stems("The_end")
